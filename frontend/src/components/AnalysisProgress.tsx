import React, { useMemo } from 'react';
import { AnalysisProgressProps, InputType, LiveSnapshot, TimeEstimate } from '../api/types';
import { formatElapsedTime } from '../hooks/useElapsedTime';
import styles from './AnalysisProgress.module.css';

interface Phase {
  label: string;
  duration: number;
}

// Phases for single image analysis
const SINGLE_IMAGE_PHASES: Phase[] = [
  { label: 'Uploading image...', duration: 3 },
  { label: 'Processing screenshot...', duration: 5 },
  { label: 'Analyzing UI patterns...', duration: 20 },
  { label: 'Identifying potential traps...', duration: 15 },
  { label: 'Generating report...', duration: 10 },
  { label: 'Finalizing...', duration: 7 },
];

// Phases for multi-image analysis
const MULTI_IMAGE_PHASES: Phase[] = [
  { label: 'Uploading images...', duration: 5 },
  { label: 'Processing screenshots...', duration: 10 },
  { label: 'Analyzing UI patterns across screens...', duration: 40 },
  { label: 'Detecting cross-page traps...', duration: 30 },
  { label: 'Aggregating findings...', duration: 20 },
  { label: 'Generating comprehensive report...', duration: 15 },
  { label: 'Finalizing...', duration: 10 },
];

// Phases for video analysis
const VIDEO_PHASES: Phase[] = [
  { label: 'Uploading video...', duration: 10 },
  { label: 'Extracting key frames...', duration: 20 },
  { label: 'Processing frames...', duration: 30 },
  { label: 'Analyzing interaction patterns...', duration: 60 },
  { label: 'Detecting motion-dependent traps...', duration: 45 },
  { label: 'Aggregating findings across timeline...', duration: 30 },
  { label: 'Generating comprehensive report...', duration: 20 },
  { label: 'Finalizing...', duration: 15 },
];

function getPhases(inputType?: InputType): Phase[] {
  switch (inputType) {
    case 'video':
      return VIDEO_PHASES;
    case 'multi_image':
      return MULTI_IMAGE_PHASES;
    default:
      return SINGLE_IMAGE_PHASES;
  }
}

function getCurrentPhase(elapsedTime: number, phases: Phase[]): Phase {
  let accumulated = 0;

  for (const phase of phases) {
    accumulated += phase.duration;
    if (elapsedTime < accumulated) {
      return phase;
    }
  }

  return phases[phases.length - 1];
}

function calculateProgress(elapsedTime: number, isComplete?: boolean): number {
  if (isComplete) return 100;
  // Curve fitted to: t=60s → 50%, t=120s → 90%, holds at 90% thereafter.
  // Derived: A=250, k=ln(1.25)/60  |  t=30s ≈ 26%  |  t=90s ≈ 71%
  return Math.min(90, 250 * (1 - Math.exp(-Math.log(1.25) / 60 * elapsedTime)));
}

function getInputTypeLabel(inputType?: InputType, fileCount?: number): string {
  switch (inputType) {
    case 'video':
      return 'Video Recording';
    case 'multi_image':
      return `${fileCount || 'Multiple'} Screenshots`;
    default:
      return 'Screenshot';
  }
}

function getHelpText(inputType?: InputType, estimatedTime?: TimeEstimate): string {
  if (estimatedTime) {
    return 'Analysis may take several minutes. Please keep this window open.';
  }

  switch (inputType) {
    case 'video':
      return 'Video analysis may take several minutes. Please keep this window open.';
    case 'multi_image':
      return 'Analysis may take several minutes. Please keep this window open.';
    default:
      return 'Analysis may take several minutes. Please keep this window open.';
  }
}

function getExtendedWaitThreshold(inputType?: InputType): number {
  switch (inputType) {
    case 'video':
      return 600; // 10 minutes
    case 'multi_image':
      return 300; // 5 minutes
    default:
      return 180; // 3 minutes
  }
}

const SEVERITY_LABEL: Record<string, string> = { critical: 'Critical', moderate: 'Moderate', minor: 'Minor' };

/** Findings found so far, newest first (live findings). */
const LiveFindingsList: React.FC<{ live: LiveSnapshot }> = ({ live }) => {
  const findings = [...live.findings].reverse();
  const multi = (live.screens_total ?? 0) > 1;
  return (
    <section className={styles.live} aria-live="polite">
      <h4 className={styles.liveTitle}>
        {findings.length === 0 ? 'Findings will appear here as they\u2019re found'
          : `${findings.length} ${findings.length === 1 ? 'finding' : 'findings'} so far`}
      </h4>
      {findings.length > 0 && (
        <ul className={styles.liveList}>
          {findings.map((f, i) => (
            <li key={`${f.trap_name}-${f.headline}`} className={`${styles.liveItem} ${i === 0 ? styles.liveNew : ''}`}>
              <div className={styles.liveMeta}>
                <span className={`${styles.sev} ${styles[`sev_${f.severity}`] ?? ''}`}>{SEVERITY_LABEL[f.severity] ?? f.severity}</span>
                <span className={styles.liveTrap}>{f.trap_name}</span>
                {multi && f.screen_index !== null && <span className={styles.liveScreen}>Screen {f.screen_index + 1}</span>}
              </div>
              <p className={styles.liveHeadline}>{f.headline}</p>
            </li>
          ))}
        </ul>
      )}
      <p className={styles.liveNote}>
        A preview: the full report also looks across the whole design, so it may merge, add or adjust findings.
      </p>
    </section>
  );
};

export const AnalysisProgress: React.FC<AnalysisProgressProps> = ({
  elapsedTime,
  onCancel,
  inputType,
  fileCount,
  estimatedTime,
  isComplete,
  live,
}) => {
  const phases = useMemo(() => getPhases(inputType), [inputType]);
  const currentPhase = useMemo(() => getCurrentPhase(elapsedTime, phases), [elapsedTime, phases]);
  const progress = useMemo(() => calculateProgress(elapsedTime, isComplete), [elapsedTime, isComplete]);
  const inputLabel = useMemo(() => getInputTypeLabel(inputType, fileCount), [inputType, fileCount]);
  const helpText = useMemo(() => getHelpText(inputType, estimatedTime), [inputType, estimatedTime]);
  const extendedWaitThreshold = useMemo(() => getExtendedWaitThreshold(inputType), [inputType]);

  const isExtendedWait = elapsedTime > extendedWaitThreshold;

  return (
    <div className={styles.container}>
      <div className={styles.iconContainer}>
        <svg className={styles.spinner} viewBox="0 0 50 50">
          <circle
            className={styles.spinnerPath}
            cx="25"
            cy="25"
            r="20"
            fill="none"
            strokeWidth="4"
          />
        </svg>
      </div>

      <h3 className={styles.title}>Analyzing Your Design</h3>

      {inputType && inputType !== 'single_image' && (
        <p className={styles.inputType}>
          {inputLabel}
        </p>
      )}

      <p className={styles.elapsed}>
        {formatElapsedTime(elapsedTime)} elapsed
      </p>

      <div className={styles.progressBar}>
        <div
          className={styles.progressFill}
          style={{ width: `${progress}%` }}
        />
      </div>

      <p className={styles.phaseLabel}>
        {live?.phase === 'merging' ? 'Looking across the whole design and writing the report...' : currentPhase.label}
      </p>

      <p className={styles.helpText}>
        {helpText}
      </p>

      {isExtendedWait && (
        <p className={styles.extendedWait}>
          Taking longer than usual. Complex designs may require additional processing time.
        </p>
      )}

      {live && <LiveFindingsList live={live} />}

      {onCancel && (
        <button
          type="button"
          className={styles.cancelButton}
          onClick={onCancel}
        >
          Cancel
        </button>
      )}
    </div>
  );
};

export default AnalysisProgress;
