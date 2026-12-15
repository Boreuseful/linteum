import { useStrings } from "../../hooks/useStrings";
import { useAppState } from "../../hooks/useStore";
import type { Strings } from "../../strings";

export function contextPolicyNoticeText(
  strings: Strings,
  policy: unknown,
): string | null {
  if (policy === "passthrough") return strings.settings.contextPolicyPassthrough;
  if (policy === "compacting") return strings.settings.contextPolicyCompacting;
  return null;
}

export function ContextPolicyNotice({
  sectionKey,
}: {
  sectionKey: string;
}) {
  const strings = useStrings();
  const { configuration } = useAppState();
  if (sectionKey !== "agent.context") return null;

  const policy = configuration.fields["agent.context.policy"]?.value;
  const text = contextPolicyNoticeText(strings, policy);
  if (!text) return null;

  const passthrough = policy === "passthrough";
  return (
    <div className={passthrough ? "config-warning-banner" : "settings-hint"}>
      <p>{text}</p>
      <p className="small muted">{strings.settings.contextNewSessionScope}</p>
      <p className="small muted">{strings.settings.contextNoDerived}</p>
    </div>
  );
}
