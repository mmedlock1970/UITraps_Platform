import React from 'react';
import styles from './CreditTracker.module.css';

/**
 * AI credits remaining, top right of the Analyzer and Chat pages (and alone, ?mode=credits, for the
 * WordPress Connector page). Subscription credits are used first and reset monthly; purchased
 * credits never expire. Only the purchased number turns orange, and only at zero (Steve,
 * 2026-12-19): an empty subscription is normal mid-month while purchased credits remain.
 */
interface CreditTrackerProps {
  monthlyLeft: number;
  purchasedLeft: number;
  purchaseUrl?: string;
  /** Standalone (its own iframe): no outer margins, fills the frame. */
  standalone?: boolean;
}

export const CreditTracker: React.FC<CreditTrackerProps> = ({ monthlyLeft, purchasedLeft, purchaseUrl, standalone }) => (
  <div className={`${styles.wrap} ${standalone ? styles.standalone : ''}`}>
  <div className={styles.tracker} aria-label="AI credits remaining">
    <span className={styles.heading}>AI Credits Remaining</span>
    <div className={styles.row}>
      <span className={styles.text}>
        <span className={styles.label}>Subscription</span>
        <span className={styles.sub}>Used first / Reset monthly</span>
      </span>
      <span className={styles.num}>{monthlyLeft}</span>
    </div>
    <div className={styles.row}>
      <span className={styles.text}>
        <span className={styles.label}>Purchased</span>
        <span className={styles.sub}>Never expire</span>
      </span>
      <span className={`${styles.num} ${purchasedLeft <= 0 ? styles.numEmpty : ''}`}>{purchasedLeft}</span>
    </div>
  </div>
  {purchaseUrl && (
    <a className={styles.buy} href={purchaseUrl} target="_top" rel="noopener">
      Purchase more
    </a>
  )}
  </div>
);
