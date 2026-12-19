import React from 'react';
import styles from './CreditTracker.module.css';

/**
 * Credits remaining, as one line: "Remaining AI Credits: 635 | Get more" (Steve, 2026-12-19:
 * one combined number, subscription + purchased). Shown top right of the Analyzer and Chat pages,
 * and alone (?mode=credits) for the WordPress Connector page. The number turns orange at 0.
 * `compact` and `standalone` are kept for the places that pass them; the line looks the same.
 */
interface CreditTrackerProps {
  monthlyLeft: number;
  purchasedLeft: number;
  purchaseUrl?: string;
  standalone?: boolean;
  compact?: boolean;
  /** Small and quiet (Analyzer page, just above the form). */
  subtle?: boolean;
}

export const CreditTracker: React.FC<CreditTrackerProps> = ({ monthlyLeft, purchasedLeft, purchaseUrl, standalone, subtle }) => {
  const total = Math.max(0, monthlyLeft) + Math.max(0, purchasedLeft);
  return (
    <div className={`${styles.line} ${standalone ? styles.standalone : ''} ${subtle ? styles.subtle : ''}`} aria-label={`Remaining AI credits: ${total}`}>
      <span className={styles.label}>Remaining AI Credits:</span>
      <span className={`${styles.num} ${total <= 0 ? styles.numEmpty : ''}`}>{total}</span>
      {purchaseUrl && (
        <>
          <span className={styles.sep} aria-hidden="true">|</span>
          <a className={styles.buy} href={purchaseUrl} target="_top" rel="noopener">Get more</a>
        </>
      )}
    </div>
  );
};
