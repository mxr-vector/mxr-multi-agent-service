import { ElMessage } from "element-plus";

/** 校验并保存 Blob 为本地文件：空响应或统一 JSON 错误直接提示，不落盘。 */
export async function saveBlobFile(blob: Blob, filename: string): Promise<boolean> {
  if (!blob || blob.size === 0) {
    ElMessage.error("下载失败：文件内容为空");
    return false;
  }
  if (blob.type.includes("application/json")) {
    let message = "下载失败";
    try {
      const payload = JSON.parse(await blob.text()) as { msg?: string };
      if (payload?.msg) message = payload.msg;
    } catch {
      // 非 JSON 错误内容沿用默认提示
    }
    ElMessage.error(message);
    return false;
  }
  const objectUrl = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = objectUrl;
  link.download = filename;
  link.style.display = "none";
  document.body.appendChild(link);
  link.click();
  setTimeout(() => {
    document.body.removeChild(link);
    URL.revokeObjectURL(objectUrl);
  }, 2000);
  return true;
}
