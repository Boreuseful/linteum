//! Connection supervisor: connect/spawn, hello, command forwarding, reconnect.

use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use serde_json::{Map, Value};
use tokio::sync::mpsc;
use tokio::task::JoinHandle;

use crate::protocol::{CommandResult, ErrorInfo};
use crate::viewmodel::{CommandSpec, ConnectionEvent, Input, Limits};

use super::Transport;
use super::broker::{BrokerHandle, CommandBroker, CommandError};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    Spawn,
    Attach,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SupervisorControl {
    ReconnectNow,
    RestartChild,
    Shutdown,
}

#[derive(Debug, Clone)]
pub struct BackoffConfig {
    pub initial: Duration,
    pub max: Duration,
}

impl Default for BackoffConfig {
    fn default() -> Self {
        Self {
            initial: Duration::from_millis(500),
            max: Duration::from_secs(30),
        }
    }
}

#[derive(Debug, Clone)]
pub struct Backoff {
    config: BackoffConfig,
    attempt: u32,
}

impl Backoff {
    pub fn new(config: BackoffConfig) -> Self {
        Self { config, attempt: 0 }
    }

    /// Exponential delay with a deterministic 0–15% jitter. The jitter keeps
    /// reconnect storms from aligning without making tests flaky.
    pub fn next_delay(&mut self) -> Duration {
        let exponent = self.attempt.min(10);
        let base = self.config.initial.saturating_mul(1_u32 << exponent);
        let capped = base.min(self.config.max);
        self.attempt = self.attempt.saturating_add(1);
        let jitter = capped / 10;
        capped + jitter * (self.attempt % 3) / 2
    }

    pub fn reset(&mut self) {
        self.attempt = 0;
    }
}

/// A connect strategy. The real implementations are added when `run_app` is
/// wired; tests use a scripted connector.
#[async_trait]
pub trait Connector: Send + Sync {
    async fn connect(&self) -> Result<Box<dyn Transport>, super::TransportError>;
    fn mode(&self) -> Mode;

    /// Recent stderr lines from the spawned gateway child (spawn mode). The
    /// attach connectors have no child and return nothing (§7.5).
    fn stderr_tail(&self) -> Vec<String> {
        Vec::new()
    }
}

pub struct SupervisorConfig {
    pub connector: Arc<dyn Connector>,
    pub backoff: BackoffConfig,
}

#[derive(Debug, Clone)]
pub enum SupervisorExit {
    Closed,
    Fatal(ErrorInfo),
}

pub fn handshake_spec() -> CommandSpec {
    let mut args = Map::new();
    args.insert("protocol".to_owned(), Value::from(1_u64));
    args.insert(
        "client".to_owned(),
        serde_json::json!({
            "name": "linteum-tui",
            "version": env!("CARGO_PKG_VERSION"),
        }),
    );
    args.insert(
        "features".to_owned(),
        serde_json::json!(["view", "replay", "approval", "artifacts"]),
    );
    CommandSpec {
        name: "hello".to_owned(),
        args,
        session_id: None,
    }
}

pub fn check_features(features: &[String]) -> Result<(), Box<ErrorInfo>> {
    let has = |name: &str| features.iter().any(|feature| feature == name);
    if has("view") && has("replay") {
        Ok(())
    } else {
        Err(Box::new(error_info(
            "E_PROTOCOL",
            "gateway does not advertise view/replay",
        )))
    }
}

pub async fn run_supervisor(
    config: SupervisorConfig,
    input_tx: mpsc::Sender<Input>,
    mut command_rx: mpsc::Receiver<CommandSpec>,
    mut control_rx: mpsc::Receiver<SupervisorControl>,
) -> SupervisorExit {
    let mut backoff = Backoff::new(config.backoff);
    let mut first_connection = true;

    loop {
        let _ = input_tx
            .send(Input::Connection(ConnectionEvent::Connecting))
            .await;

        tracing::info!(mode = ?config.connector.mode(), "connecting to gateway");
        let transport = match config.connector.connect().await {
            Ok(transport) => transport,
            Err(error) => {
                if config.connector.mode() == Mode::Spawn {
                    // The supervisor stays alive so `r`/`q` on the fatal
                    // screen can restart the child or quit (§7.5).
                    let info = error_info("E_SPAWN_FAILED", error.to_string());
                    match spawn_fatal_wait(info, &input_tx, &mut control_rx).await {
                        WaitOutcome::ReconnectNow => continue,
                        WaitOutcome::Shutdown => return SupervisorExit::Closed,
                        WaitOutcome::Timeout => unreachable!("spawn fatal wait has no timeout"),
                    }
                }
                let _ = input_tx
                    .send(Input::Connection(ConnectionEvent::Disconnected {
                        reason: error.to_string(),
                        retryable: true,
                    }))
                    .await;
                match wait_or_control(&mut control_rx, backoff.next_delay()).await {
                    WaitOutcome::Timeout | WaitOutcome::ReconnectNow => continue,
                    WaitOutcome::Shutdown => return SupervisorExit::Closed,
                }
            }
        };

        let (broker, handle) = CommandBroker::new(transport, Duration::from_secs(30));
        let mut broker_task: JoinHandle<Option<i32>> = tokio::spawn(broker.run(input_tx.clone()));

        let hello = handle.send(handshake_spec()).await;
        let result = match hello {
            Ok(result) => result,
            Err(error) => {
                let info = match error {
                    CommandError::Timeout => error_info("E_REQUEST_TIMEOUT", "hello timed out"),
                    CommandError::Transport(message) => error_info("E_TRANSPORT", message),
                    CommandError::Protocol(message) => error_info("E_PROTOCOL", message),
                    CommandError::Gateway(info) => *info,
                    CommandError::Closed => {
                        error_info("E_CONNECTION_CLOSED", "connection closed during hello")
                    }
                };
                if config.connector.mode() == Mode::Spawn {
                    close_and_join(&handle, &mut broker_task).await;
                    match spawn_fatal_wait(info, &input_tx, &mut control_rx).await {
                        WaitOutcome::ReconnectNow => continue,
                        WaitOutcome::Shutdown => return SupervisorExit::Closed,
                        WaitOutcome::Timeout => unreachable!("spawn fatal wait has no timeout"),
                    }
                }
                broker_task.abort();
                let _ = input_tx
                    .send(Input::Connection(ConnectionEvent::Disconnected {
                        reason: info.message.clone(),
                        retryable: true,
                    }))
                    .await;
                match wait_or_control(&mut control_rx, backoff.next_delay()).await {
                    WaitOutcome::Timeout | WaitOutcome::ReconnectNow => continue,
                    WaitOutcome::Shutdown => return SupervisorExit::Closed,
                }
            }
        };

        if result.result.get("protocol").and_then(Value::as_u64) != Some(1) {
            let info = error_info("E_PROTOCOL_VERSION", "gateway protocol is not 1");
            if config.connector.mode() == Mode::Spawn {
                close_and_join(&handle, &mut broker_task).await;
                match spawn_fatal_wait(info, &input_tx, &mut control_rx).await {
                    WaitOutcome::ReconnectNow => continue,
                    WaitOutcome::Shutdown => return SupervisorExit::Closed,
                    WaitOutcome::Timeout => unreachable!("spawn fatal wait has no timeout"),
                }
            }
            broker_task.abort();
            let _ = input_tx
                .send(Input::Connection(ConnectionEvent::Fatal {
                    error: info.clone(),
                }))
                .await;
            return SupervisorExit::Fatal(info);
        }
        let features: Vec<String> = result
            .result
            .get("features")
            .and_then(Value::as_array)
            .map(|items| {
                items
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::to_owned)
                    .collect()
            })
            .unwrap_or_default();
        if let Err(info) = check_features(&features) {
            let info = *info;
            if config.connector.mode() == Mode::Spawn {
                close_and_join(&handle, &mut broker_task).await;
                match spawn_fatal_wait(info, &input_tx, &mut control_rx).await {
                    WaitOutcome::ReconnectNow => continue,
                    WaitOutcome::Shutdown => return SupervisorExit::Closed,
                    WaitOutcome::Timeout => unreachable!("spawn fatal wait has no timeout"),
                }
            }
            broker_task.abort();
            let _ = input_tx
                .send(Input::Connection(ConnectionEvent::Fatal {
                    error: info.clone(),
                }))
                .await;
            return SupervisorExit::Fatal(info);
        }
        tracing::info!(?features, "gateway connected");
        let limits = parse_limits(result.result.get("limits"));
        let max_command_bytes = limits.max_command_bytes;
        let instance_id = parse_instance_id(result.result.get("instance_id"));
        let connected = if first_connection {
            ConnectionEvent::Connected {
                features,
                limits,
                instance_id,
            }
        } else {
            ConnectionEvent::Reconnected {
                features,
                instance_id,
            }
        };
        let _ = input_tx.send(Input::Connection(connected)).await;
        first_connection = false;
        backoff.reset();

        let mut reconnect = false;
        let mut shutdown = false;
        let mut broker_done = false;
        // The broker task's exit status. Captured when the broker-done branch
        // fires: a completed `JoinHandle` must not be polled again.
        let mut broker_status: Option<i32> = None;
        loop {
            tokio::select! {
                command = command_rx.recv() => {
                    let Some(spec) = command else {
                        shutdown = true;
                        break;
                    };
                    if spec.name == "__attachment_local" {
                        let result = perform_local_image(
                            &handle, &spec, max_command_bytes,
                        ).await;
                        if input_tx.send(Input::CommandResult(result)).await.is_err() {
                            shutdown = true;
                            break;
                        }
                        continue;
                    }
                    let send = handle.send(spec);
                    tokio::pin!(send);
                    let result = tokio::select! {
                        result = &mut send => result,
                        control = control_rx.recv() => {
                            match control {
                                Some(SupervisorControl::ReconnectNow)
                                | Some(SupervisorControl::RestartChild) => {
                                    reconnect = true;
                                }
                                Some(SupervisorControl::Shutdown) | None => {
                                    shutdown = true;
                                }
                            }
                            break;
                        }
                    };
                    let forwarded = match result {
                        Ok(result) => input_tx.send(Input::CommandResult(result)).await,
                        Err(error) => input_tx
                            .send(Input::CommandResult(synthetic_error(error)))
                            .await,
                    };
                    if forwarded.is_err() {
                        shutdown = true;
                        break;
                    }
                }
                control = control_rx.recv() => {
                    match control {
                        Some(SupervisorControl::ReconnectNow)
                        | Some(SupervisorControl::RestartChild) => {
                            reconnect = true;
                            break;
                        }
                        Some(SupervisorControl::Shutdown) | None => {
                            shutdown = true;
                            break;
                        }
                    }
                }
                status = &mut broker_task => {
                    broker_done = true;
                    broker_status = status.ok().flatten();
                    break;
                }
            }
        }
        if shutdown {
            // Closing the request channel lets the broker call the writer's
            // `close`, which performs the child teardown in spawn mode.
            drop(handle);
            let _ = tokio::time::timeout(Duration::from_secs(10), &mut broker_task).await;
            return SupervisorExit::Closed;
        }
        if reconnect {
            // Close the old transport and wait for the broker before
            // respawning: never leave the previous child running (§7.5).
            close_and_join(&handle, &mut broker_task).await;
            continue;
        }
        debug_assert!(broker_done);
        let status = broker_status;
        if config.connector.mode() == Mode::Spawn {
            // The child exited on its own. Report it and stay alive until the
            // user restarts (`r`) or quits; do not respawn automatically.
            tracing::error!(?status, "gateway child exited");
            let _ = input_tx
                .send(Input::Connection(ConnectionEvent::ChildExited {
                    status,
                    stderr_tail: config.connector.stderr_tail(),
                }))
                .await;
            match wait_for_spawn_control(&mut control_rx).await {
                WaitOutcome::ReconnectNow => continue,
                WaitOutcome::Shutdown => return SupervisorExit::Closed,
                WaitOutcome::Timeout => unreachable!("spawn control wait has no timeout"),
            }
        }

        let _ = input_tx
            .send(Input::Connection(ConnectionEvent::Disconnected {
                reason: "connection lost".to_owned(),
                retryable: true,
            }))
            .await;
        match wait_or_control(&mut control_rx, backoff.next_delay()).await {
            WaitOutcome::Timeout | WaitOutcome::ReconnectNow => continue,
            WaitOutcome::Shutdown => return SupervisorExit::Closed,
        }
    }
}

enum WaitOutcome {
    Timeout,
    ReconnectNow,
    Shutdown,
}

async fn wait_or_control(
    control_rx: &mut mpsc::Receiver<SupervisorControl>,
    delay: Duration,
) -> WaitOutcome {
    tokio::select! {
        _ = tokio::time::sleep(delay) => WaitOutcome::Timeout,
        control = control_rx.recv() => match control {
            Some(SupervisorControl::ReconnectNow)
            | Some(SupervisorControl::RestartChild) => WaitOutcome::ReconnectNow,
            Some(SupervisorControl::Shutdown) | None => WaitOutcome::Shutdown,
        },
    }
}

/// Wait (without a timeout) for a restart request or shutdown. Spawn-mode
/// child exits and failures wait here so the fatal screen's `r`/`q` work.
async fn wait_for_spawn_control(control_rx: &mut mpsc::Receiver<SupervisorControl>) -> WaitOutcome {
    match control_rx.recv().await {
        Some(SupervisorControl::RestartChild) | Some(SupervisorControl::ReconnectNow) => {
            WaitOutcome::ReconnectNow
        }
        Some(SupervisorControl::Shutdown) | None => WaitOutcome::Shutdown,
    }
}

/// Emit the fatal event and stay alive until the user restarts or quits.
/// Spawn mode only (§7.5); a failed respawn emits `Fatal` again and waits.
async fn spawn_fatal_wait(
    info: ErrorInfo,
    input_tx: &mpsc::Sender<Input>,
    control_rx: &mut mpsc::Receiver<SupervisorControl>,
) -> WaitOutcome {
    let _ = input_tx
        .send(Input::Connection(ConnectionEvent::Fatal { error: info }))
        .await;
    wait_for_spawn_control(control_rx).await
}

/// Close the transport through the broker and wait (bounded) for the broker
/// task to end. A stuck broker is aborted; dropping its writer then triggers
/// the best-effort child kill in `StdioChildWriter::drop`.
async fn close_and_join(handle: &BrokerHandle, broker_task: &mut JoinHandle<Option<i32>>) {
    let _ = handle.close_transport().await;
    if tokio::time::timeout(Duration::from_secs(10), &mut *broker_task)
        .await
        .is_err()
    {
        tracing::warn!("broker did not stop after transport close; aborting");
        broker_task.abort();
    }
}

/// Read the optional `hello` instance id. Pre-v0.4 gateways omit it; a blank
/// string is treated the same as absent so a malformed value never looks like
/// a real gateway identity.
fn parse_instance_id(value: Option<&Value>) -> Option<String> {
    value
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .map(str::to_owned)
}

fn parse_limits(value: Option<&Value>) -> Limits {
    let object = value.and_then(Value::as_object);
    let field = |name: &str| {
        object
            .and_then(|object| object.get(name))
            .and_then(Value::as_u64)
            .unwrap_or(0)
    };
    Limits {
        max_command_bytes: field("max_command_bytes"),
        max_frame_bytes: field("max_frame_bytes"),
        client_queue_frames: field("client_queue_frames"),
        history_page_size: field("history_page_size"),
    }
}

fn image_error_info(code: &str, message: impl Into<String>) -> ErrorInfo {
    ErrorInfo {
        code: code.to_owned(),
        source: "gateway".to_owned(),
        location: "connection::supervisor".to_owned(),
        message: message.into(),
        exc_type: None,
        detail: String::new(),
        retryable: false,
        enters_history: false,
        context: Value::Null,
    }
}

fn local_failure_result(client_message_id: &str, error: ErrorInfo) -> CommandResult {
    CommandResult {
        v: 1,
        id: String::new(),
        reply_to: String::new(),
        ok: false,
        result: serde_json::json!({"client_message_id": client_message_id}),
        error: Some(error),
        name: Some("user.message".to_owned()),
    }
}

fn error_from_result(result: &CommandResult) -> ErrorInfo {
    result
        .error
        .clone()
        .unwrap_or_else(|| image_error_info("E_INTERNAL", "gateway command failed"))
}

async fn perform_local_image(
    handle: &BrokerHandle,
    spec: &CommandSpec,
    max_command_bytes: u64,
) -> CommandResult {
    use base64::Engine as _;

    let client_message_id = spec
        .args
        .get("client_message_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let path = spec
        .args
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let text = spec
        .args
        .get("text")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let session_id = spec.session_id.clone();
    if path.is_empty() {
        return local_failure_result(
            &client_message_id,
            image_error_info("E_IMAGE_INVALID", "image path is empty"),
        );
    }
    let metadata = match tokio::fs::metadata(&path).await {
        Ok(metadata) => metadata,
        Err(error) => {
            return local_failure_result(
                &client_message_id,
                image_error_info(
                    "E_IMAGE_UNAVAILABLE",
                    format!("image file unavailable: {error}"),
                ),
            );
        }
    };
    if !metadata.is_file() {
        return local_failure_result(
            &client_message_id,
            image_error_info("E_IMAGE_INVALID", "target is not a regular file"),
        );
    }
    if metadata.len() > 64 * 1024 * 1024 {
        return local_failure_result(
            &client_message_id,
            image_error_info("E_IMAGE_TOO_LARGE", "image file is too large"),
        );
    }
    let bytes = match tokio::fs::read(&path).await {
        Ok(bytes) => bytes,
        Err(error) => {
            return local_failure_result(
                &client_message_id,
                image_error_info(
                    "E_IMAGE_UNAVAILABLE",
                    format!("failed to read image: {error}"),
                ),
            );
        }
    };
    let name = std::path::Path::new(&path)
        .file_name()
        .and_then(|value| value.to_str())
        .unwrap_or("image");
    let max_command = if max_command_bytes > 0 {
        max_command_bytes as usize
    } else {
        262_144usize
    };
    let base64_full = base64::engine::general_purpose::STANDARD.encode(&bytes);
    let attachment: Option<Value>;
    if base64_full.len() + 1024 <= max_command {
        let mut args = Map::new();
        args.insert("data".into(), Value::String(base64_full));
        args.insert("name".into(), Value::String(name.to_owned()));
        let result = match handle
            .send(CommandSpec {
                name: "attachment.admit".to_owned(),
                args,
                session_id: session_id.clone(),
            })
            .await
        {
            Ok(result) if result.ok => result,
            Ok(result) => {
                return local_failure_result(&client_message_id, error_from_result(&result));
            }
            Err(error) => {
                return local_failure_result(
                    &client_message_id,
                    synthetic_error(error).error.unwrap(),
                );
            }
        };
        attachment = result.result.get("attachment").cloned();
    } else {
        let chunk_size = ((max_command.saturating_sub(4096)) * 3 / 4).max(1024);
        let upload_id = uuid::Uuid::new_v4().simple().to_string();
        let mut final_attachment = None;
        for (index, chunk) in bytes.chunks(chunk_size).enumerate() {
            let eof = (index + 1) * chunk_size >= bytes.len();
            let mut args = Map::new();
            args.insert("upload_id".into(), Value::String(upload_id.clone()));
            args.insert(
                "data".into(),
                Value::String(base64::engine::general_purpose::STANDARD.encode(chunk)),
            );
            args.insert("eof".into(), Value::Bool(eof));
            if index == 0 {
                args.insert("name".into(), Value::String(name.to_owned()));
            }
            let result = match handle
                .send(CommandSpec {
                    name: "attachment.upload".to_owned(),
                    args,
                    session_id: session_id.clone(),
                })
                .await
            {
                Ok(result) if result.ok => result,
                Ok(result) => {
                    return local_failure_result(&client_message_id, error_from_result(&result));
                }
                Err(error) => {
                    return local_failure_result(
                        &client_message_id,
                        synthetic_error(error).error.unwrap(),
                    );
                }
            };
            if eof {
                final_attachment = result.result.get("attachment").cloned();
            }
        }
        attachment = final_attachment;
    }
    let Some(attachment) = attachment else {
        return local_failure_result(
            &client_message_id,
            image_error_info("E_IMAGE_UNAVAILABLE", "gateway returned no attachment"),
        );
    };
    let mut content: Vec<Value> = Vec::new();
    if !text.is_empty() {
        content.push(serde_json::json!({"type": "text", "text": text}));
    }
    content.push(attachment);
    let mut args = Map::new();
    args.insert("content".into(), Value::Array(content));
    args.insert(
        "client_message_id".into(),
        Value::String(client_message_id.clone()),
    );
    let mut result = match handle
        .send(CommandSpec {
            name: "user.message".to_owned(),
            args,
            session_id,
        })
        .await
    {
        Ok(result) => result,
        Err(error) => {
            let mut failed = synthetic_error(error);
            failed.name = Some("user.message".to_owned());
            failed.result = serde_json::json!({"client_message_id": client_message_id});
            return failed;
        }
    };
    if result.name.is_none() {
        result.name = Some("user.message".to_owned());
    }
    if result.result.get("client_message_id").is_none() {
        result.result = serde_json::json!({"client_message_id": client_message_id});
    }
    result
}

fn synthetic_error(error: CommandError) -> CommandResult {
    let code = match &error {
        CommandError::Timeout => "E_REQUEST_TIMEOUT",
        CommandError::Transport(_) => "E_TRANSPORT",
        CommandError::Gateway(info) => &info.code,
        CommandError::Protocol(_) => "E_PROTOCOL",
        CommandError::Closed => "E_CONNECTION_CLOSED",
    };
    CommandResult {
        v: 1,
        id: String::new(),
        reply_to: String::new(),
        ok: false,
        result: Value::Null,
        error: Some(error_info(code, error.to_string())),
        name: None,
    }
}

fn error_info(code: &str, message: impl Into<String>) -> ErrorInfo {
    ErrorInfo {
        code: code.to_owned(),
        source: "gateway".to_owned(),
        location: "connection::supervisor".to_owned(),
        message: message.into(),
        exc_type: None,
        detail: String::new(),
        retryable: false,
        enters_history: false,
        context: Value::Null,
    }
}
