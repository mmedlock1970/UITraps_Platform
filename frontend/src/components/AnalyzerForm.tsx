import React, { useState, useCallback, useRef, useEffect } from 'react';
import { ContentType, KbVersion, Profile, UserContext } from '../api/types';
import { FormSnapshot } from '../services/analysisHistory';
import { countScreens, getFigmaEstimate, getPdfEstimate } from '../api/client';
import styles from './AnalyzerForm.module.css';

export interface FormSubmitPayload {
  files: File[];
  context: UserContext;
  formSnapshot: FormSnapshot;
  /** Screens counted when the design was added: the analysis is charged exactly what was shown. */
  screenCountId?: string;
}

interface AnalyzerFormProps {
  onSubmit: (payload: FormSubmitPayload) => void;
  disabled?: boolean;
  initialValues?: FormSnapshot;
  // No longer shown here: the credit tracker sits top right of the page (CreditTracker in App).
  monthlyLeft?: number | null;
  purchasedLeft?: number | null;
  purchaseUrl?: string;
  /** Shown top right of the intro: the credit tracker. */
  aside?: React.ReactNode;
  // Server address, for the credit estimate next to Run (PDF pages / Figma frame size).
  apiEndpoint?: string;
  // Login token, for the Figma credit estimate (signed-in users only).
  token?: string;
}

function platformToContentType(platform: string, productDomain: string): ContentType {
  const p = platform.toLowerCase();
  const d = productDomain.toLowerCase();
  if (p.includes('iphone') || p.includes('ios') || p.includes('android') || p.includes('ipad') || p.includes('tablet')) return 'mobile_app';
  if (p.includes('desktop application')) return 'desktop_app';
  if (d.includes('gaming') || p.includes('game')) return 'game';
  return 'website';
}

const ALL_TENETS = [
  'UNDERSTANDABLE', 'COMFORTABLE', 'RESPONSIVE',
  'EFFICIENT',      'ACCURATE',    'PROTECTIVE',
  'HABITUATING',    'BEAUTIFUL',
] as const;

const TENET_COLORS: Record<string, string> = {
  UNDERSTANDABLE: '#2B4C6F',
  COMFORTABLE:    '#D1492E',
  RESPONSIVE:     '#E0AE22',
  EFFICIENT:      '#AF1C66',
  ACCURATE:       '#45A24C',
  PROTECTIVE:     '#642FA1',
  HABITUATING:    '#1F7DA8',
  BEAUTIFUL:      '#E37209',
};

function tenetTextColor(_hex: string): string {
  return '#ffffff';
}

function tenetLightBg(hex: string): string {
  const r = Math.round(parseInt(hex.slice(1, 3), 16) * 0.10 + 255 * 0.90);
  const g = Math.round(parseInt(hex.slice(3, 5), 16) * 0.10 + 255 * 0.90);
  const b = Math.round(parseInt(hex.slice(5, 7), 16) * 0.10 + 255 * 0.90);
  return `rgb(${r}, ${g}, ${b})`;
}

function assembleContext(fields: {
  platform: string; productDomain: string; screenName: string;
  expLevel: string; techSavvy: string; frequency: string; taskList: Array<{ name: string; description: string }>;
  priorProducts: string; userDesc: string; extraContext: string; productContext: string;
  physicalEnv: string; lighting: string; gripPosition: string; attentionalState: string;
  kbVersion: KbVersion; selectedTenets: string[];
  verbosity: 'brief' | 'standard'; pass1Model: 'opus' | 'sonnet';
  figmaLink: string; thoroughMode: boolean; mode: 'single' | 'twopass'; reportStyle: 'trap';
  profile: Profile;
  inputType: 'screenshot' | 'video' | 'flow_diagram';
}): UserContext {
  const { platform, productDomain, screenName, expLevel, techSavvy,
          frequency, taskList, priorProducts, userDesc, extraContext, productContext,
          physicalEnv, lighting, gripPosition, attentionalState, kbVersion, selectedTenets,
          verbosity, figmaLink, thoroughMode, mode, reportStyle, profile, inputType } = fields;

  const isWebsite = linkKind(figmaLink) === 'website';
  const combinedExtra = [
    (figmaLink.trim() && inputType !== 'flow_diagram' && !isWebsite) ? `Design file: ${figmaLink.trim()}` : '',
    extraContext,
  ].filter(Boolean).join('\n');

  const formatParts = [
    platform && productDomain ? `${platform} — ${productDomain}` : platform || productDomain,
    screenName ? `Screen: ${screenName}` : '',
  ].filter(Boolean);

  const userParts = [
    userDesc ? `Target users: ${userDesc}` : '',
    expLevel ? `Experience with product: ${expLevel}` : '',
    techSavvy ? `Tech savviness: ${techSavvy}` : '',
    frequency ? `Frequency of use: ${frequency}` : '',
    priorProducts ? `Experience with similar interfaces: ${priorProducts.charAt(0).toUpperCase() + priorProducts.slice(1)}` : '',
  ].filter(Boolean);

  const designName = screenName.trim() || undefined;

  return {
    users: userParts.join('. '),
    expertise: `${expLevel}${techSavvy ? ` / ${techSavvy}` : ''}`,
    tasks: taskList
      .filter(t => t.description.trim())
      .map(t => (t.name.trim() ? `${t.name}: ${t.description}` : t.description))
      .join('. '),
    task_list: taskList.filter(t => t.description.trim()).length > 1
      ? taskList.filter(t => t.description.trim())
      : undefined,
    format: formatParts.join('. '),
    design_name: designName || undefined,
    contentType: platformToContentType(platform, productDomain),
    extra_context: combinedExtra || undefined,
    product_context: productContext || undefined,
    physical_env: physicalEnv || undefined,
    lighting: lighting || undefined,
    grip_position: gripPosition || undefined,
    attentional_state: attentionalState || undefined,
    kb_version: kbVersion,
    tenet_filter: selectedTenets.length > 0 && selectedTenets.length < ALL_TENETS.length ? selectedTenets : undefined,
    verbosity,
    // No model choice is sent: the server picks the model (Opus for analyses).
    pass1_model: undefined,
    thorough_mode: thoroughMode || undefined,
    // Two-pass is only supported for new KBs; never send it for legacy v1/v2.
    mode: (kbVersion === 'v1.1' || kbVersion === 'v2') ? mode : 'single',
    profile,
    report_style: reportStyle,
    input_type: inputType,
    figma_url: (figmaLink.trim() && inputType === 'flow_diagram' && !isWebsite) ? figmaLink.trim() : undefined,
    website_url: isWebsite ? websiteAddress(figmaLink) : undefined,
  };
}

function isImageFile(file: File) {
  return file.type.startsWith('image/');
}

// The link box takes a Figma frame link or the address of a live web page.
type LinkKind = 'none' | 'figma' | 'website' | 'invalid';
function linkKind(link: string): LinkKind {
  const t = link.trim();
  if (!t) return 'none';
  // Figma by its own address (not a page that merely mentions figma.com in a search or path).
  if (/^(https?:\/\/)?([\w-]+\.)*figma\.com\/(file|design|proto|board|make|slides)\//i.test(t)) return 'figma';
  if (/\s/.test(t)) return 'invalid';
  if (/^https?:\/\/[^\s/?#.]+(\.[^\s/?#.]+)+/i.test(t)) return 'website';
  // Without https://: a domain name (letters of any language), optional port, then path/query.
  if (/^[\p{L}\p{N}-]+(\.[\p{L}\p{N}-]+)*\.\p{L}{2,}(:\d+)?([/?#]\S*)?$/iu.test(t)) return 'website';
  return 'invalid';
}
// "example.com/pricing" → "https://example.com/pricing"
function websiteAddress(link: string): string {
  const t = link.trim();
  return /^https?:\/\//i.test(t) ? t : `https://${t}`;
}

// Multi-screen (flow) analysis sends all screens in one call; the backend hard-caps this too.
// Keep in sync with MAX_FLOW_SCREENS in backend/src/analyzer.py.
const MAX_FLOW_SCREENS = 20;

function isVideoFile(file: File) {
  return file.type.startsWith('video/');
}

const INPUT_TYPE_LABELS = {
  screenshot: 'a screenshot',
  video: 'a video',
  flow_diagram: 'a flow diagram',
} as const;

const INPUT_TYPE_CHIP_LABELS = {
  screenshot: 'Screenshot(s)',
  video: 'Video / recording',
  flow_diagram: 'Flow diagram',
} as const;

const FLOW_FILENAME_RE = /flow|diagram|journey|wireflow/i;

function inferFileType(files: File[], figmaLink: string): 'screenshot' | 'video' | 'flow_diagram' {
  if (linkKind(figmaLink) === 'figma' && files.length === 0) return 'flow_diagram';
  if (files.some(f => isVideoFile(f))) return 'video';
  if (files.some(f => FLOW_FILENAME_RE.test(f.name))) return 'flow_diagram';
  return 'screenshot';
}

// Parse the single comma-separated task field into up to three task entries (empties dropped).
function parseTaskText(text: string): Array<{ name: string; description: string }> {
  return text.split(',').map(s => s.trim()).filter(Boolean).slice(0, 3)
             .map(description => ({ name: '', description }));
}

export const AnalyzerForm: React.FC<AnalyzerFormProps> = ({ onSubmit, disabled = false, initialValues, apiEndpoint, token, aside }) => {
  const iv = initialValues;

  // Card 1 — Interface
  const [files, setFiles] = useState<File[]>([]);
  const [uploadNotice, setUploadNotice] = useState<string | null>(null);
  const [thumbnailUrls, setThumbnailUrls] = useState<string[]>([]);
  const [figmaLink, setFigmaLink] = useState(iv?.figmaLink ?? '');
  const [screenName, setScreenName] = useState(iv?.screenName ?? '');
  const [platform, setPlatform] = useState(iv?.platform ?? '');
  const [productDomain, setProductDomain] = useState(iv?.productDomain ?? '');
  const productContext = iv?.productContext ?? '';  // field removed; value retained for snapshot/context compatibility
  const [isDragover, setIsDragover] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // Card 2 — User
  const [expLevel, setExpLevel] = useState(iv?.expLevel ?? '');
  const techSavvy = iv?.techSavvy ?? '';  // field removed; value retained for snapshot/context compatibility
  const [frequency, setFrequency] = useState(iv?.frequency ?? '');
  // Up to three tasks in one comma-separated field. A restored session may hold a tasks array;
  // join it back into text. Parsed into a task list (max 3) at submit time.
  const [taskText, setTaskText] = useState<string>(
    (iv?.tasks ?? []).map(t => t.description).filter(Boolean).join(', ')
  );
  const [userDesc, setUserDesc] = useState(iv?.userDesc ?? '');
  const [priorProducts, setPriorProducts] = useState(iv?.priorProducts ?? '');

  // Card 3 — Use Environment
  const [physicalEnv, setPhysicalEnv] = useState(iv?.physicalEnv ?? '');
  const lighting = iv?.lighting ?? '';
  const [gripPosition] = useState(iv?.gripPosition ?? '');  // control removed; value retained for snapshot/context compatibility
  const [attentionalState, setAttentionalState] = useState(iv?.attentionalState ?? '');

  // Card 4 — Additional Context
  const [extraContext, setExtraContext] = useState(iv?.extraContext ?? '');

  // Card 5 — Analysis Scope
  // Knowledge base is pinned to v2 (the current KB); the version toggle was removed.
  const kbVersion: KbVersion = 'v2';
  const [selectedTenets, setSelectedTenets] = useState<string[]>(iv?.selectedTenets ?? [...ALL_TENETS]);
  const [verbosity, setVerbosity] = useState<'brief' | 'standard'>(iv?.verbosity ?? 'brief');
  // Kept for saved-form compatibility; the server chooses the model and ignores this.
  const [pass1Model] = useState<'opus' | 'sonnet'>('sonnet');
  // Thorough coverage is deprecated (inert for both surviving configs) and its toggle was
  // removed — every run is Standard. Kept as a pinned value for the payload/snapshot shape.
  const [thoroughMode] = useState(false);
  // No "Two-pass" choice (Steve, 2026-12-14): every analysis takes the same route. Kept as a
  // pinned value for the payload/snapshot shape; the server also ignores 'twopass'.
  const mode = 'single' as 'single' | 'twopass';
  const reportStyle = 'trap' as const;  // report style is fixed to By Trap (By-Issue retired)
  // Analysis profile is 'default' (Prompting + KB) — v2 always runs this config.
  const profile: Profile = 'default';
  const [lockedInputType, setLockedInputType] = useState<'screenshot' | 'video' | 'flow_diagram' | null>(iv?.lockedInputType ?? null);
  const [autoDetectedType, setAutoDetectedType] = useState<'flow_diagram' | null>(null);
  const inputType = lockedInputType ?? autoDetectedType ?? inferFileType(files, figmaLink);

  // ── Credits this analysis will use, shown next to Run (no surprises, no extra click) ──
  // 1 credit per 1-10 screenshots; a PDF or Figma frame: 1 credit per 1-10 screens found.
  // Signed in, a PDF or Figma frame is counted as soon as it's added (POST /api/count-screens) and
  // that count is the price: its countId goes with the analysis (Steve, 2026-12-19). Otherwise the
  // older size-based estimate ("about N credits") shows.
  const [creditEstimate, setCreditEstimate] = useState<{
    credits: number; about: boolean; screens?: number; screenshots?: number; pages?: number; countId?: string;
  } | null>(null);
  const [countingScreens, setCountingScreens] = useState(false);
  // A Figma link we can't open (private, wrong link, or Figma unreachable): said as soon as it's
  // pasted, with what to do, instead of only after Run.
  const [figmaProblem, setFigmaProblem] = useState<string | null>(null);
  // After fixing the sharing in Figma they come back here: check the same link again then.
  const [figmaRecheck, setFigmaRecheck] = useState(0);
  useEffect(() => {
    if (!figmaProblem) return;
    const again = () => setFigmaRecheck(n => n + 1);
    window.addEventListener('focus', again);
    return () => window.removeEventListener('focus', again);
  }, [figmaProblem]);
  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    const pdf = files.find(f => f.type === 'application/pdf' || f.name.toLowerCase().endsWith('.pdf'));
    const images = files.filter(f => f.type.startsWith('image/'));
    const link = figmaLink.trim();
    setCountingScreens(false);
    setFigmaProblem(null);

    // Count the screens (signed in); if that fails, fall back to the size-based estimate.
    const count = (target: { file?: File; figmaUrl?: string }, fallback: () => Promise<{ cost_estimate: { credits: number } }>) => {
      const useFallback = () => fallback()
        .then(r => { if (!cancelled) setCreditEstimate({ credits: r.cost_estimate.credits, about: true }); })
        .catch(() => { /* leave the general rule showing */ });
      if (!token || !apiEndpoint) { useFallback(); return; }
      setCountingScreens(true);
      countScreens({ apiEndpoint, token, ...target, signal: controller.signal })
        .then(r => {
          if (!cancelled) setCreditEstimate({ credits: r.credits, about: false, screens: r.screens, countId: r.count_id });
        })
        .catch((e: unknown) => {
          if (cancelled) return;
          const msg = e instanceof Error ? e.message : '';
          // Our clear "can't open this Figma file" messages are shown as they are.
          if (target.figmaUrl && /Anyone with the link|reach Figma|That Figma link/i.test(msg)) {
            setFigmaProblem(msg);
            return;
          }
          useFallback();
        })
        .finally(() => { if (!cancelled) setCountingScreens(false); });
    };

    if (pdf) {
      setCreditEstimate(null);
      if (apiEndpoint) count({ file: pdf }, () => getPdfEstimate({ apiEndpoint, file: pdf }));
    } else if (images.length > 0) {
      setCreditEstimate({ credits: Math.ceil(images.length / 10), about: false, screenshots: images.length });
    } else if (linkKind(link) === 'website') {
      // A live web page: one page, 1 credit (charged only if the page can be opened).
      setCreditEstimate({ credits: 1, about: false, pages: 1 });
    } else if (link && /node-id=/.test(link) && apiEndpoint) {
      setCreditEstimate(null);
      const t = setTimeout(() => {
        count({ figmaUrl: link }, () => getFigmaEstimate({ apiEndpoint, figmaUrl: link, token }));
      }, 600);
      return () => { cancelled = true; clearTimeout(t); controller.abort(); };
    } else {
      setCreditEstimate(null);
    }
    return () => { cancelled = true; controller.abort(); };
  }, [files, figmaLink, apiEndpoint, token, figmaRecheck]);
  const link = linkKind(figmaLink);
  const isWebsite = link === 'website' && files.length === 0;
  const hasDesign = files.length > 0 || /node-id=/.test(figmaLink) || isWebsite;
  const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`;
  const creditLine = !hasDesign ? null
    : countingScreens
      ? 'Analyzing file…'
    : creditEstimate
      ? (creditEstimate.pages != null ? `${plural(creditEstimate.pages, 'web page')} · `
          : creditEstimate.screens != null ? `${plural(creditEstimate.screens, 'screen')} found · `
          : creditEstimate.screenshots != null ? `${plural(creditEstimate.screenshots, 'screenshot')} · ` : '')
        + `This analysis will use ${creditEstimate.about ? 'about ' : ''}${plural(creditEstimate.credits, 'credit')}`
        + '.'
      : 'This analysis uses 1 credit per 10 screens.';

  const toggleTenet = useCallback((tenet: string) => {
    setSelectedTenets(prev =>
      prev.includes(tenet) ? prev.filter(t => t !== tenet) : [...prev, tenet]
    );
  }, []);

  const [errors, setErrors] = useState<Record<string, string>>({});
  const [formError, setFormError] = useState(false);

  // Reset manual override and auto-detection when all files and figma link are cleared
  useEffect(() => {
    if (files.length === 0 && !figmaLink.trim()) {
      setLockedInputType(null);
      setAutoDetectedType(null);
    }
  }, [files, figmaLink]);

  // Detect flow diagrams from image aspect ratio (wide images = likely a flow)
  useEffect(() => {
    const singleImage = files.length === 1 && isImageFile(files[0]) ? files[0] : null;
    if (!singleImage) { setAutoDetectedType(null); return; }
    const url = URL.createObjectURL(singleImage);
    const img = new Image();
    img.onload = () => {
      setAutoDetectedType(img.width > img.height * 1.8 ? 'flow_diagram' : null);
      URL.revokeObjectURL(url);
    };
    img.onerror = () => { setAutoDetectedType(null); URL.revokeObjectURL(url); };
    img.src = url;
    return () => URL.revokeObjectURL(url);
  }, [files]);

  // Create and revoke object URLs for image thumbnails
  useEffect(() => {
    const urls = files.map(f => isImageFile(f) ? URL.createObjectURL(f) : '');
    setThumbnailUrls(urls);
    return () => { urls.forEach(u => { if (u) URL.revokeObjectURL(u); }); };
  }, [files]);

  const validate = useCallback((): Record<string, string> => {
    const e: Record<string, string> = {};
    const kind = linkKind(figmaLink);
    const figmaFlowProvided = inputType === 'flow_diagram' && kind === 'figma';
    if (files.length === 0 && !figmaFlowProvided && kind !== 'website') {
      e.upload = kind === 'invalid'
        ? "That link doesn't look like a Figma frame or a web page address. Paste the full address, e.g. https://www.example.com/pricing"
        : 'Please upload a screenshot or PDF, or paste a Figma frame link or a web page address';
    }
    if (files.length > 0 && kind === 'website') {
      e.upload = 'Analyze either uploaded files or a web page in one analysis, not both. Remove the files or clear the web address.';
    }
    // One analysis looks at ONE Figma frame (never a whole file); a frame link carries node-id.
    if (figmaFlowProvided && !/node-id=/.test(figmaLink)) {
      e.upload = 'Please link to a single frame: in Figma, right-click the frame → Copy/Paste as → Copy link to selection.';
    }
    if (!screenName.trim()) e.screenName = 'Required';
    if (!platform) e.platform = 'Required';
    if (!productDomain) e.productDomain = 'Required';
    if (!expLevel) e.expLevel = 'Required';
    if (!userDesc.trim()) e.userDesc = 'Required';
    if (parseTaskText(taskText).length === 0) e.userGoal = 'Required';
    setErrors(e);
    return e;
  }, [files, figmaLink, lockedInputType, screenName, platform, productDomain, expLevel, userDesc, taskText]);

  const handleSubmit = useCallback((e: React.FormEvent) => {
    e.preventDefault();
    if (disabled) return;
    const errs = validate();
    if (Object.keys(errs).length > 0) {
      setFormError(true);
      const fieldOrder = ['screenName', 'upload', 'platform', 'productDomain', 'userDesc', 'expLevel', 'userGoal'];
      const idMap: Record<string, string> = {
        screenName: 'screenName', upload: 'uploadZone',
        platform: 'platform', productDomain: 'productDomain',
        userDesc: 'userDesc', expLevel: 'expLevel', userGoal: 'userGoal',
      };
      const firstField = fieldOrder.find(f => errs[f]);
      if (firstField) {
        setTimeout(() => {
          const el = document.getElementById(idMap[firstField]);
          if (el) {
            el.scrollIntoView({ behavior: 'smooth', block: 'center' });
            if (typeof (el as HTMLInputElement).focus === 'function') (el as HTMLInputElement).focus();
          }
        }, 50);
      }
      return;
    }
    setFormError(false);
    const parsedTasks = parseTaskText(taskText);
    const formSnapshot: FormSnapshot = {
      figmaLink, screenName, platform, productDomain, productContext,
      expLevel, techSavvy, frequency, tasks: parsedTasks, userDesc, priorProducts,
      physicalEnv, lighting, gripPosition, attentionalState, extraContext,
      kbVersion, selectedTenets, verbosity, pass1Model, thoroughMode, mode, reportStyle, lockedInputType,
    };
    const context = assembleContext({ platform, productDomain, screenName,
      expLevel, techSavvy, frequency, taskList: parsedTasks, priorProducts, userDesc, extraContext, productContext,
      physicalEnv, lighting, gripPosition, attentionalState, kbVersion, selectedTenets,
      verbosity, pass1Model, figmaLink, thoroughMode, mode, reportStyle, profile, inputType });
    onSubmit({ files, context, formSnapshot, screenCountId: creditEstimate?.countId });
  }, [disabled, validate, files, figmaLink, screenName, platform, productDomain, productContext,
      expLevel, techSavvy, frequency, taskText, userDesc, priorProducts, extraContext,
      physicalEnv, lighting, gripPosition, attentionalState, kbVersion, selectedTenets,
      verbosity, pass1Model, thoroughMode, mode, reportStyle, lockedInputType, onSubmit, creditEstimate]);

  const handleFileChange = useCallback((newFiles: FileList | null) => {
    if (!newFiles || newFiles.length === 0) return;
    setFiles(prev => {
      const combined = [...prev, ...Array.from(newFiles)];
      // One analysis takes ONE PDF, or up to MAX_FLOW_SCREENS images (each image may show one
      // screen or several). Keep the rule here with a clear message rather than failing later.
      const isPdf = (f: File) => f.type === 'application/pdf' || f.name.toLowerCase().endsWith('.pdf');
      const pdfs = combined.filter(isPdf);
      if (pdfs.length > 0 && combined.length > 1) {
        // The newest PDF replaces everything else.
        const latest = pdfs[pdfs.length - 1];
        setUploadNotice(`One analysis takes either one PDF or up to ${MAX_FLOW_SCREENS} screenshots — kept ${latest.name} only.`);
        return [latest];
      }
      if (combined.filter(isImageFile).length > MAX_FLOW_SCREENS) {
        setUploadNotice(`One analysis takes up to ${MAX_FLOW_SCREENS} screenshots — extra images were not added.`);
        let kept = 0;
        return combined.filter(f => !isImageFile(f) || kept++ < MAX_FLOW_SCREENS);
      }
      setUploadNotice(null);
      return combined;
    });
  }, []);

  const handleRemoveFile = useCallback((index: number) => {
    setFiles(prev => prev.filter((_, i) => i !== index));
  }, []);

  const handleDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    setIsDragover(false);
    handleFileChange(e.dataTransfer.files);
  }, [handleFileChange]);

  return (
    <form className={styles.form} onSubmit={handleSubmit} noValidate>

      <div className={styles.intro}>
        {/* The intro text lives on the WordPress page (Steve, 2026-12-19). */}
        {/* "Required fields" on the left; remaining credits on the right, just above the form. */}
        <div className={styles.introFoot}>
          <div className={styles.requiredNote}>
            <span className={styles.requiredDot} />
            Required fields
          </div>
          {aside}
        </div>
      </div>

      {/* ── Card 1: The Interface ── */}
      <div className={styles.card}>
        <div className={styles.cardHeader}>
          <div className={styles.cardNum}>1</div>
          <div className={styles.cardHeaderText}>
            <h2>The Interface</h2>
            <p>What are we analyzing?</p>
          </div>
        </div>
        <div className={styles.cardBody}>

          <div className={styles.field}>
            <label className={styles.fieldLabel} htmlFor="screenName">
              <span className={styles.req} />
              Give a name to this analysis
            </label>
            <input
              id="screenName"
              type="text"
              className={`${styles.input} ${errors.screenName ? styles.inputError : ''}`}
              placeholder="e.g., Product X onboarding flow, screen 1"
              value={screenName}
              onChange={e => setScreenName(e.target.value)}
              disabled={disabled}
            />
            {errors.screenName && <p className={styles.fieldError}>{errors.screenName}</p>}
          </div>

          <div className={styles.field}>
            <label className={styles.fieldLabel}>
              <span className={styles.req} />
              Upload screenshots or provide a link
            </label>
            <div
              id="uploadZone"
              className={`${styles.uploadZone} ${isDragover ? styles.uploadZoneDragover : ''} ${files.length > 0 ? styles.uploadZoneActive : ''}`}
              onDragOver={e => { e.preventDefault(); setIsDragover(true); }}
              onDragLeave={() => setIsDragover(false)}
              onDrop={handleDrop}
              onClick={() => fileInputRef.current?.click()}
            >
              <input
                ref={fileInputRef}
                type="file"
                accept="image/png,image/jpeg,image/webp,application/pdf"
                multiple
                onChange={e => handleFileChange(e.target.files)}
                style={{ display: 'none' }}
              />
              {files.length === 0 ? (
                <>
                  <div className={styles.uploadIcon}>↑</div>
                  <p className={styles.uploadPrimary}><span>Click to upload screenshot</span> or drag and drop</p>
                  <p className={styles.uploadSecondary}>PNG · JPG · WEBP · PDF</p>
                </>
              ) : (
                <>
                  <div className={styles.thumbnailGrid} onClick={e => e.stopPropagation()}>
                    {files.map((file, i) => (
                      <div key={i} className={styles.thumbnailItem}>
                        {isImageFile(file) && thumbnailUrls[i] ? (
                          <img src={thumbnailUrls[i]} alt={file.name} className={styles.thumbnailImg} />
                        ) : (
                          <div className={styles.thumbnailNonImage}>
                            <span>{isVideoFile(file) ? '▶' : '📄'}</span>
                            <span>{isVideoFile(file) ? 'Video' : 'PDF'}</span>
                          </div>
                        )}
                        <button
                          type="button"
                          className={styles.thumbnailRemove}
                          onClick={() => handleRemoveFile(i)}
                          title="Remove"
                        >×</button>
                      </div>
                    ))}
                  </div>
                  <p className={styles.uploadPrimary} style={{ marginTop: 10 }}>
                    <span>{files.length} file{files.length > 1 ? 's' : ''} selected</span>
                    {' '}— <span>click to add more</span>
                  </p>
                </>
              )}
            </div>
            {/* Screens and credits for uploads, as soon as they're added (balance shows top right). */}
            {creditLine && files.length > 0 && (
              <p className={`${styles.creditInfo} ${countingScreens ? styles.creditInfoBusy : ''}`} role="status" aria-live="polite">
                {countingScreens && <span className={styles.creditSpinner} aria-hidden="true" />}{creditLine}
              </p>
            )}
            <div className={styles.uploadDivider}>or paste a Figma frame link or a live web page address</div>
            <input
              id="figmaLinkInput"
              type="text"
              className={styles.input}
              placeholder="figma.com/design/…  or  https://www.example.com/page"
              value={figmaLink}
              onChange={e => setFigmaLink(e.target.value)}
              disabled={disabled}
            />
            {errors.upload && <p className={styles.fieldError}>{errors.upload}</p>}
            {uploadNotice && <p className={styles.fieldHint} role="status">{uploadNotice}</p>}
            {/* Screens and credits for a Figma link: under the link box (uploads show theirs above). */}
            {figmaProblem && files.length === 0 && (
              <p className={styles.figmaProblem} role="alert">{figmaProblem}</p>
            )}
            {creditLine && files.length === 0 && !figmaProblem && (
              <p className={`${styles.creditInfo} ${countingScreens ? styles.creditInfoBusy : ''}`} role="status" aria-live="polite">
                {countingScreens && <span className={styles.creditSpinner} aria-hidden="true" />}{creditLine}
              </p>
            )}
            {isWebsite && (
              <p className={styles.fieldHint}>
                Public pages only. If the site blocks automated visitors, needs a sign-in, or is down,
                we’ll tell you and you won’t be charged. You can upload screenshots of the page instead.
              </p>
            )}
            {(files.length > 0 || figmaLink.trim()) && (
              <div className={styles.inferredTypeStrip}>
                <span className={styles.inferredTypeLabel}>
                  {isWebsite
                    ? 'Web page address detected — we’ll open the page, take a full-page screenshot and analyze it.'
                    : link === 'invalid' && files.length === 0 && !errors.upload
                    ? 'Paste a Figma frame link or a full web page address (https://…).'
                    : figmaLink.trim() && files.length === 0
                    ? 'Figma link detected — will analyze as a flow diagram.'
                    : `Looks like ${INPUT_TYPE_LABELS[inputType]}.`}
                </span>
                {files.length > 0 && (
                  <span className={styles.inferredTypeAlts}>
                    <span className={styles.inferredTypeChangeLabel}>Change to:</span>
                    {(['screenshot', 'video', 'flow_diagram'] as const)
                      .filter(t => t !== inputType)
                      .map(t => (
                        <button
                          key={t}
                          type="button"
                          className={styles.inferredTypeChip}
                          onClick={() => setLockedInputType(t)}
                          disabled={disabled}
                        >
                          {INPUT_TYPE_CHIP_LABELS[t]}
                        </button>
                      ))}
                  </span>
                )}
                {inputType === 'flow_diagram' && files.length === 0 && (
                  <p className={styles.fieldHint} style={{ marginTop: 6 }}>
                    Prototype connections will be extracted automatically. Both per-screen and flow-level analysis will run.
                  </p>
                )}
                {inputType === 'flow_diagram' && files.length > 0 && (
                  <p className={styles.fieldHint} style={{ marginTop: 6 }}>
                    Include all connected screens and their navigation arrows in a single file.
                  </p>
                )}
              </div>
            )}
          </div>

          <div className={`${styles.fieldGrid} ${styles.twoCol}`}>
            <div className={styles.field}>
              <label className={styles.fieldLabel} htmlFor="platform">
                <span className={styles.req} />
                Platform
              </label>
              <select
                id="platform"
                className={`${styles.select} ${errors.platform ? styles.inputError : ''}`}
                value={platform}
                onChange={e => setPlatform(e.target.value)}
                disabled={disabled}
              >
                <option value="" disabled>Select one</option>
                <optgroup label="Mobile">
                  <option>Mobile app (iOS / Android)</option>
                  <option>Tablet app</option>
                  <option>Mobile web browser</option>
                </optgroup>
                <optgroup label="Desktop">
                  <option>Desktop web browser</option>
                  <option>Desktop application</option>
                </optgroup>
                <optgroup label="Other devices">
                  <option>Smart TV / streaming device</option>
                  <option>Kiosk / public terminal</option>
                  <option>Wearable or specialty device</option>
                </optgroup>
                <option>Other</option>
              </select>
              {errors.platform && <p className={styles.fieldError}>{errors.platform}</p>}
            </div>

            <div className={styles.field}>
              <label className={styles.fieldLabel} htmlFor="productDomain">
                <span className={styles.req} />
                Product domain
              </label>
              <select
                id="productDomain"
                className={`${styles.select} ${errors.productDomain ? styles.inputError : ''}`}
                value={productDomain}
                onChange={e => setProductDomain(e.target.value)}
                disabled={disabled}
              >
                <option value="" disabled>Select one</option>
                <option>E-commerce / retail</option>
                <option>Finance / banking</option>
                <option>Health / medical</option>
                <option>Travel / navigation</option>
                <option>Productivity / work tools</option>
                <option>Entertainment / media</option>
                <option>Social / communication</option>
                <option>Education</option>
                <option>Smart home / IoT</option>
                <option>Gaming</option>
                <option>Government / civic</option>
                <option>Other</option>
              </select>
              {errors.productDomain && <p className={styles.fieldError}>{errors.productDomain}</p>}
            </div>

          </div>

        </div>
      </div>

      {/* ── Card 2: The User and their goals ── */}
      <div className={styles.card}>
        <div className={styles.cardHeader}>
          <div className={styles.cardNum}>2</div>
          <div className={styles.cardHeaderText}>
            <h2>The User and their goals
              <span className={styles.info}>
                <button type="button" className={styles.infoBtn} aria-label="Why this matters">i</button>
                <span className={styles.infoPop} role="tooltip">
                  <strong>Why this matters</strong>
                  Many Traps are only visible when we know what users already understand and what they are trying to do. The more precisely you describe the user, the more accurate the analysis.
                </span>
              </span>
            </h2>
            <p>Who will use this interface, and what do they already know?</p>
          </div>
        </div>
        <div className={styles.cardBody}>

          <div className={`${styles.fieldGrid} ${styles.threeCol}`}>

            <div className={`${styles.field} ${styles.span3}`}>
              <label className={styles.fieldLabel} htmlFor="userDesc">
                <span className={styles.req} />
                Describe the intended users of this interface
              </label>
              <input
                id="userDesc"
                type="text"
                className={`${styles.input} ${errors.userDesc ? styles.inputError : ''}`}
                placeholder="e.g., Adults 55+, low tech confidence, first smartphone users. Or: Healthcare professionals, clinical setting, time-pressured."
                value={userDesc}
                onChange={e => setUserDesc(e.target.value)}
                disabled={disabled}
              />
              <p className={styles.fieldHint}>Age, occupation, accessibility needs, domain expertise — anything relevant to how they'll interact with this UI.</p>
              {errors.userDesc && <p className={styles.fieldError}>{errors.userDesc}</p>}
            </div>

            <div className={styles.field}>
              <label className={styles.fieldLabel} htmlFor="expLevel">
                <span className={styles.req} />
                Experience with this product
              </label>
              <select
                id="expLevel"
                className={`${styles.select} ${errors.expLevel ? styles.inputError : ''}`}
                value={expLevel}
                onChange={e => setExpLevel(e.target.value)}
                disabled={disabled}
              >
                <option value="" disabled>Select one</option>
                <option>New users (first time or few sessions)</option>
                <option>Mixed — new and returning</option>
                <option>Mostly returning users</option>
                <option>Long-term regular users</option>
              </select>
              {errors.expLevel && <p className={styles.fieldError}>{errors.expLevel}</p>}
            </div>

            <div className={styles.field}>
              <label className={styles.fieldLabel} htmlFor="priorProducts">
                Experience with similar interfaces
                <span className={styles.opt}>optional</span>
              </label>
              <select
                id="priorProducts"
                className={styles.select}
                value={priorProducts}
                onChange={e => setPriorProducts(e.target.value)}
                disabled={disabled}
              >
                <option value="">— Select one —</option>
                <option value="none">None — this type of product is new to them</option>
                <option value="some">Some — has used a comparable product</option>
                <option value="extensive">Extensive — power user of similar products</option>
              </select>
            </div>

            <div className={styles.field}>
              <label className={styles.fieldLabel} htmlFor="frequency">
                How often will users interact with this product?
                <span className={styles.opt}>optional</span>
              </label>
              <select
                id="frequency"
                className={styles.select}
                value={frequency}
                onChange={e => setFrequency(e.target.value)}
                disabled={disabled}
              >
                <option value="">— Select one —</option>
                <option>One-time or rare</option>
                <option>Occasional — monthly</option>
                <option>Regular — weekly</option>
                <option>Frequent — daily or more</option>
              </select>
            </div>

            <div className={`${styles.field} ${styles.span3}`}>
              <label className={styles.fieldLabel} htmlFor="userGoal">
                <span className={styles.req} />
                Enter up to three user tasks to evaluate, separated by commas
              </label>
              <input
                id="userGoal"
                type="text"
                className={`${styles.input} ${errors.userGoal ? styles.inputError : ''}`}
                placeholder="e.g., Complete a purchase, Find and book a flight"
                value={taskText}
                onChange={e => setTaskText(e.target.value)}
                disabled={disabled}
              />
              {errors.userGoal && <p className={styles.fieldError}>{errors.userGoal}</p>}
            </div>

          </div>
        </div>
      </div>

      {/* ── Card 3: Use Environment ── */}
      <div className={styles.card}>
        <div className={styles.cardHeader}>
          <div className={styles.cardNum}>3</div>
          <div className={styles.cardHeaderText}>
            <h2>Use Environment
              <span className={styles.info}>
                <button type="button" className={styles.infoBtn} aria-label="Why this matters">i</button>
                <span className={styles.infoPop} role="tooltip">
                  <strong>Why this matters</strong>
                  The context of use — where users are, what else they're doing, and how much attention they can give the interface — shapes which risks are real and how severe they are. The more detail you provide, the sharper the analysis.
                </span>
              </span>
            </h2>
            <p>Where and how will this interface be used?</p>
          </div>
        </div>
        <div className={styles.cardBody}>
          <div className={`${styles.fieldGrid} ${styles.twoCol}`}>
            <div className={styles.field}>
              <label className={styles.fieldLabel} htmlFor="physicalEnv">
                Physical environment
                <span className={styles.opt}>optional</span>
              </label>
              <select
                id="physicalEnv"
                className={styles.select}
                value={physicalEnv}
                onChange={e => setPhysicalEnv(e.target.value)}
                disabled={disabled}
              >
                <option value="">— Select one —</option>
                <option value="desk">At a desk or workstation</option>
                <option value="stationary">Stationary, away from a desk (couch, café, waiting area)</option>
                <option value="moving">On the go — walking, commuting, outdoors, or in a vehicle</option>
                <option value="hands_free">Mounted display, kiosk, or hands-free setting</option>
              </select>
            </div>
            <div className={styles.field}>
              <label className={styles.fieldLabel} htmlFor="attentionalState">
                Typically, how focused are users on this interface?
                <span className={styles.opt}>optional</span>
              </label>
              <select
                id="attentionalState"
                className={styles.select}
                value={attentionalState}
                onChange={e => setAttentionalState(e.target.value)}
                disabled={disabled}
              >
                <option value="">— Select one —</option>
                <option value="fully_focused">Fully focused — this is their only active task</option>
                <option value="mostly_focused">Mostly focused, but in a distracting setting</option>
                <option value="divided">Divided — managing this alongside something else</option>
                <option value="peripheral">Mostly elsewhere — this interface is a secondary task</option>
              </select>
            </div>
          </div>
        </div>
      </div>

      {/* ── Card 4: Additional Context ── */}
      <div className={styles.card}>
        <div className={styles.cardHeader}>
          <div className={styles.cardNum}>4</div>
          <div className={styles.cardHeaderText}>
            <h2>Additional Context</h2>
            <p>Anything else that would help calibrate the analysis.</p>
          </div>
        </div>
        <div className={styles.cardBody}>
          <div className={styles.field}>
            <label className={styles.fieldLabel} htmlFor="extraContext">
              Add any additional context
              <span className={styles.opt}>optional</span>
            </label>
            <input
              id="extraContext"
              type="text"
              className={styles.input}
              placeholder="Product purpose, technical constraints, recent changes, hypotheses to test, or competitive context."
              value={extraContext}
              onChange={e => setExtraContext(e.target.value)}
              disabled={disabled}
            />
          </div>
        </div>
      </div>

      {/* ── Card 5: Analysis Scope ── */}
      <div className={styles.card}>
        <div className={styles.cardHeader}>
          <div className={styles.cardNum}>5</div>
          <div className={styles.cardHeaderText}>
            <h2>Analysis Scope</h2>
            <p>Narrow to specific Tenets for a faster result, or leave all selected for a complete review.</p>
          </div>
        </div>
        <div className={styles.cardBody}>

          {/* Tenet selector */}
          <div className={styles.field}>
            <label className={styles.fieldLabel}>Tenets to analyze</label>
            <p className={styles.fieldHint} style={{ marginBottom: 10 }}>
              {selectedTenets.length === ALL_TENETS.length
                ? 'All eight Tenets will be evaluated (default).'
                : `Focusing on ${selectedTenets.length} Tenet${selectedTenets.length > 1 ? 's' : ''}: ${selectedTenets.join(', ')}.`}
            </p>
            <div className={styles.tenetGrid}>
              {ALL_TENETS.map(tenet => (
                <button
                  key={tenet}
                  type="button"
                  className={`${styles.tenetBtn} ${selectedTenets.includes(tenet) ? styles.tenetBtnActive : ''}`}
                  style={{
                    '--tenet-color': TENET_COLORS[tenet],
                    '--tenet-text': tenetTextColor(TENET_COLORS[tenet]),
                    '--tenet-bg-light': tenetLightBg(TENET_COLORS[tenet]),
                  } as React.CSSProperties}
                  onClick={() => toggleTenet(tenet)}
                  disabled={disabled}
                >
                  {tenet}
                </button>
              ))}
            </div>
            {selectedTenets.length < ALL_TENETS.length && (
              <button
                type="button"
                className={styles.tenetClearBtn}
                onClick={() => setSelectedTenets([...ALL_TENETS])}
                disabled={disabled}
              >
                Select all Tenets
              </button>
            )}
          </div>

          <hr className={styles.fieldDivider} />

          {/* Compact option row — segmented controls side by side (labels only, no per-option prose) */}
          <div className={styles.scopeOpts}>
            {/* No model picker: the system chooses the model for each task (Steve, 2026-12-14). */}

            {/* No "Analysis depth" choice: every analysis takes the same route (Steve, 2026-12-14). */}

            {/* Report detail */}
            <div className={styles.scopeOpt}>
              <p className={styles.scopeOptLabel}>Report detail</p>
              <div className={styles.kbVersionGroup}>
                {(['brief', 'standard'] as const).map(v => (
                  <button
                    key={v}
                    type="button"
                    className={`${styles.kbVersionBtn} ${verbosity === v ? styles.kbVersionBtnActive : ''}`}
                    onClick={() => setVerbosity(v)}
                    disabled={disabled}
                  >
                    {v === 'standard' ? 'Standard' : 'Brief'}
                  </button>
                ))}
              </div>
            </div>
          </div>

        </div>
      </div>

      {/* ── Submit ── */}
      <div className={styles.submitCard}>
        {formError && (
          <p className={styles.formErrorBanner}>
            Please complete all required fields before running the analysis.
          </p>
        )}
        <div className={styles.submitText}>
          <h3>Ready to analyze.</h3>
          <p>Analysis times will vary from one to several minutes depending on the number of screens and tasks.</p>
        </div>
        <button type="submit" className={styles.btnSubmit} disabled={disabled}>
          Run Analysis
          <span className={styles.btnArrow}>→</span>
        </button>
      </div>

    </form>
  );
};

export default AnalyzerForm;
