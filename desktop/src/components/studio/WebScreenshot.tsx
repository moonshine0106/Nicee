import { useEffect, useId, useRef, useState } from "react";
import { Maximize, SearchMinus, SearchPlus, X } from "reicon-react";
import type { WorkflowCandidateDto } from "../../shared/types";
import { ModalDialog } from "../ui/ModalDialog";
import { NiceIcon } from "../ui/NiceIcon";
import "./webScreenshot.css";

interface Screenshot {
  key: string;
  label: string;
  variant?: "A" | "B";
  revision: string;
  src: string;
}

// A refreshed task may replace a candidate while its screenshot is still loading.
export function useWebScreenshot(mission: string, candidate: WorkflowCandidateDto | null | undefined,
  variant?: "A" | "B", exactRevision = false, before = false) {
  const id = candidate?.candidate_id;
  const sha = candidate?.candidate_head_sha;
  const web = candidate?.web;
  const key = (before ? web?.before_image_sha256 : web?.screenshot)
    ? JSON.stringify([mission, id, sha, web?.status, before, before ? web?.before_image_sha256 : web?.image_sha256]) : null;
  const [image, setImage] = useState<{ key: string; src: string } | null>(null);

  useEffect(() => {
    setImage(null);
    if (!key || !id) return;
    let active = true;
    async function load(key: string, id: string) {
      try {
        const result = exactRevision || before
          ? await window.niceDesktop.webResult(mission, id, before ? "beforeImage" : "image", sha)
          : await window.niceDesktop.webResult(mission, id, "image");
        if (!active) return;
        if (!result.ok || !result.image) throw new Error("Missing screenshot");
        const img = new Image();
        img.src = "data:image/jpeg;base64," + result.image;
        await img.decode();
        if (active) setImage({ key, src: img.src });
      } catch {
        if (active) setImage({ key, src: "" });
      }
    }
    void load(key, id);
    return () => { active = false; };
  }, [mission, id, key, sha, exactRevision, before]);

  if (!key || !sha) return null;
  return { key, variant, label: before ? "操作前" : variant ? `方案 ${variant}` : "网页", revision: sha.slice(0, 8),
    src: image?.key === key ? image.src : undefined };
}

export type ScreenshotState = ReturnType<typeof useWebScreenshot>;

export function WebScreenshot({ shot, other }: { shot: ScreenshotState; other?: ScreenshotState }) {
  if (!shot) return null;
  if (!shot.src) return <p className="text-muted" role="status">
    {shot.src === undefined ? "正在加载截图…" : "截图不可用"}
  </p>;

  const images = [{ ...shot, src: shot.src }];
  if (other?.src) {
    const alternate = { ...other, src: other.src };
    if (other.variant === "A") images.unshift(alternate);
    else images.push(alternate);
  }
  return <ScreenshotViewer key={shot.key} images={images} initial={shot.key} />;
}

function ScreenshotViewer({ images, initial }: { images: Screenshot[]; initial: string }) {
  const titleId = useId();
  const [active, setActive] = useState<string | null>(null);
  const [zoom, setZoom] = useState(false);
  const thumb = images.find(image => image.key === initial)!;
  const current = images.find(image => image.key === active);
  const pair = images.length === 2;
  const stage = useRef<HTMLDivElement>(null);

  function toggleZoom(x = 0.5, y = 0.5) {
    setZoom(!zoom);
    if (!zoom) requestAnimationFrame(() => {
      const el = stage.current;
      if (el) el.scrollTo(el.scrollWidth * x - el.clientWidth / 2, el.scrollHeight * y - el.clientHeight / 2);
    });
  }
  return <>
    <button type="button" className="web-thumbnail" aria-haspopup="dialog"
      aria-label={`放大查看${thumb.label}截图`} onClick={() => { setZoom(false); setActive(initial); }}>
      <img src={thumb.src} alt="网页验收时的实际画面" />
      <NiceIcon icon={Maximize} />
    </button>
    <ModalDialog open={!!current} className="screenshot-dialog" labelledBy={titleId}
      onResolve={() => setActive(null)}>
      {current && <div className="screenshot-viewer" onKeyDown={event => {
        if (event.key === "Escape") {
          event.preventDefault();
          setActive(null);
          return;
        }
        if (!pair || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) return;
        if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
        event.preventDefault();
        setActive(images[event.key === "ArrowLeft" ? 0 : 1].key);
      }}>
        <header>
          <h2 id={titleId}>验收截图</h2>
          <code aria-live="polite">{current.label} · {current.revision}</code>
          {pair && <div className="screenshot-switch" role="group" aria-label="切换截图">
            {images.map(image => <button key={image.key} type="button" aria-pressed={current === image}
              onClick={() => setActive(image.key)}>{image.label}</button>)}
          </div>}
          <button type="button" className="btn-ghost" aria-pressed={zoom} onClick={() => toggleZoom()}>
            <NiceIcon icon={zoom ? SearchMinus : SearchPlus} />{zoom ? "适应窗口" : "放大"}
          </button>
          <button type="button" aria-label="关闭截图" className="btn-ghost" onClick={() => setActive(null)}>
            <NiceIcon icon={X} />
          </button>
        </header>
        <div ref={stage} className="screenshot-stage" tabIndex={0} data-zoom={zoom}>
          <img src={current.src} alt={current.label + "验收截图"} draggable={false}
            onClick={event => {
              const bounds = event.currentTarget.getBoundingClientRect();
              toggleZoom((event.clientX - bounds.left) / bounds.width, (event.clientY - bounds.top) / bounds.height);
            }} />
        </div>
      </div>}
    </ModalDialog>
  </>;
}
