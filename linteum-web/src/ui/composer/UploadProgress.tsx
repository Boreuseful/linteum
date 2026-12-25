import { useStrings } from "../../hooks/useStrings";

export function UploadProgress({ progress }: { progress: number }) {
  const strings = useStrings();
  const percent = Math.round(Math.max(0, Math.min(1, progress)) * 100);
  return (
    <span
      className="composer-upload-progress"
      role="progressbar"
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={percent}
      aria-label={strings.composer.uploading}
      title={`${strings.composer.uploading} ${percent}%`}
    >
      <svg viewBox="0 0 36 36" aria-hidden="true">
        <circle
          className="composer-upload-track"
          cx="18"
          cy="18"
          r="15"
          fill="none"
          strokeWidth="3"
        />
        <circle
          className="composer-upload-ring"
          cx="18"
          cy="18"
          r="15"
          fill="none"
          strokeWidth="3"
          strokeLinecap="round"
          pathLength={100}
          strokeDasharray={100}
          strokeDashoffset={100 - percent}
        />
      </svg>
      <span className="composer-upload-percent">{percent}%</span>
    </span>
  );
}
