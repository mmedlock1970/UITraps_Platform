/**
 * Single chat message component.
 *
 * Renders user messages as right-aligned bubbles and assistant messages
 * as left-aligned bubbles. Analysis results render as full-width cards
 * with embedded HTML report content.
 */

import React from 'react';
import DOMPurify from 'dompurify';
import ReactMarkdown, { type Components } from 'react-markdown';
import { PURCHASE_CREDITS_URL } from '../links';
import remarkGfm from 'remark-gfm';
import { ChatMessage as ChatMessageType } from '../api/types';
import { OptionsWidget } from './OptionsWidget';
import styles from './ChatMessage.module.css';

interface ChatMessageProps {
  message: ChatMessageType;
  onWidgetChoice?: (messageId: string, choiceId: string) => void;
}

const SANITIZE_CONFIG = {
  ALLOWED_TAGS: [
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'br', 'hr',
    'ul', 'ol', 'li', 'strong', 'em', 'a', 'code', 'pre',
    'table', 'thead', 'tbody', 'tr', 'th', 'td',
    'div', 'span', 'section', 'img',
  ],
  ALLOWED_ATTR: ['class', 'id', 'href', 'target', 'rel', 'style', 'src', 'alt', 'title'],
};

function formatTime(date: Date): string {
  return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

// Full markdown (headings, lists, tables, auto-linked URLs). react-markdown ignores raw HTML
// in the text by default, so model output can't inject markup.
const markdownComponents: Components = {
  // Our own account pages open in the whole window (the chat sits in an iframe on the site);
  // anything else opens in a new tab.
  a: ({ node: _node, ...props }) => (props.href ?? '').startsWith(PURCHASE_CREDITS_URL)
    ? <a {...props} target="_top" />
    : <a {...props} target="_blank" rel="noopener noreferrer" />,
};

export const ChatMessageComponent: React.FC<ChatMessageProps> = React.memo(({ message, onWidgetChoice }) => {
  const { role, content, mode, sources, timestamp, reportHtml, widgetType, widgetChoices, widgetUsed } = message;
  const isUser = role === 'user';

  // Analysis result message — render as a card
  if (mode === 'analysis' && reportHtml) {
    const cleanHtml = DOMPurify.sanitize(reportHtml, SANITIZE_CONFIG);

    return (
      <div className={styles.message}>
        <div className={styles.avatar}>AI</div>
        <div className={styles.analysisCard}>
          <div className={styles.analysisHeader}>
            Trap Analysis Results
          </div>
          <div
            className={styles.analysisContent}
            dangerouslySetInnerHTML={{ __html: cleanHtml }}
          />
        </div>
      </div>
    );
  }

  // Standard chat bubble
  const messageClass = `${styles.message} ${isUser ? styles.user : styles.assistant}`;

  return (
    <div className={messageClass}>
      <div className={styles.avatar}>{isUser ? 'U' : 'AI'}</div>
      <div className={styles.content}>
        <div className={styles.bubble}>
          {isUser ? (
            <p className={styles.userText}>{content}</p>
          ) : (
            <ReactMarkdown remarkPlugins={[remarkGfm]} components={markdownComponents}>
              {content}
            </ReactMarkdown>
          )}
        </div>
        {widgetType === 'options' && widgetChoices && (
          <OptionsWidget
            choices={widgetChoices}
            disabled={widgetUsed}
            onChoice={(choiceId) => onWidgetChoice?.(message.id, choiceId)}
          />
        )}
        {sources && sources.length > 0 && (
          <div className={styles.sources}>
            <strong>Sources: </strong>
            {sources.map((url, i) => (
              <a key={i} href={url} target="_blank" rel="noopener noreferrer">
                {new URL(url).pathname.replace(/\/$/, '').split('/').pop() || url}
              </a>
            ))}
          </div>
        )}
        <div className={styles.timestamp}>{formatTime(timestamp)}</div>
      </div>
    </div>
  );
});

ChatMessageComponent.displayName = 'ChatMessage';
