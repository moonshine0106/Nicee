import type { WishFile } from "../../shared/types";

// Each encoded file has its own padding. Count only the original bytes.
export function wishFileBytes(data: string): number {
  return data.length / 4 * 3 - (data.endsWith("==") ? 2 : data.endsWith("=") ? 1 : 0);
}

export async function readWishFile(file: File): Promise<WishFile> {
  if (!file.size || file.size > 20000000) throw new Error(file.name + " 为空或超过 20 MB。");
  let bytes: Uint8Array;
  let mime: WishFile["mime"] = "text/plain";
  if (file.type.startsWith("image/")) {
    if (!["image/jpeg", "image/png", "image/webp"].includes(file.type)) throw new Error("请选择 PNG、JPEG 或 WebP 图片。");
    const bitmap = await createImageBitmap(file);
    try {
      const canvas = document.createElement("canvas");
      const scale = Math.min(1, 1600 / Math.max(bitmap.width, bitmap.height));
      canvas.width = Math.max(1, Math.round(bitmap.width * scale));
      canvas.height = Math.max(1, Math.round(bitmap.height * scale));
      const ctx = canvas.getContext("2d")!;
      ctx.fillStyle = "white";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      mime = "image/jpeg";
      let data = canvas.toDataURL(mime, 0.86).split(",")[1];
      if (data.length > 620000) data = canvas.toDataURL(mime, 0.64).split(",")[1];
      return { name: file.name, mime, data };
    } finally { bitmap.close(); }
  }
  if (file.size > 128000) throw new Error("文本过长，请截取相关内容。");
  bytes = new Uint8Array(await file.arrayBuffer());
  const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  if (!text.trim() || text.includes("\0") || text.length > 32000 || text.startsWith("%PDF-"))
    throw new Error("请提供 32000 字以内的 UTF-8 文本或图片。");
  let binary = "";
  for (const b of bytes) binary += String.fromCharCode(b);
  return { name: file.name, mime, data: btoa(binary) };
}
