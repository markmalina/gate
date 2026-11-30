import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { runInNewContext } from "node:vm";

const html = await readFile(new URL("../app/api/saved_media_viewer.html", import.meta.url), "utf8");
const script = html.split("<script>")[1].split("</script>")[0];
const original = Buffer.from("%PDF-1.7\nGate media regression fixture\n");
const filename = "Контрольный файл.pdf";
const signedUrl = "https://files.oaiusercontent.com/file?sig=a%2fb%2B&se=1";

async function card({ host = {}, openai, respondDownload } = {}) {
  const elements = Object.fromEntries(["status", "player", "open", "save"].map((id) => [id, {
    addEventListener(name, callback) { this[name] = callback; },
  }]));
  const requests = [];
  const window = { openai, addEventListener(method, listener) { this[method] = listener; } };
  const parent = {
    postMessage(request) {
      if (!request.id) return;
      requests.push(request);
      const reply = (result) => window.message({ source: parent, data: {
        jsonrpc: "2.0", id: request.id, result,
      } });
      switch (request.method) {
        case "ui/initialize":
          reply({ hostCapabilities: host });
          break;
        case "tools/call":
          reply({ structuredContent: { offset: 0, size: original.length },
            _meta: { base64: original.toString("base64") } });
          break;
        default:
          reply(respondDownload?.());
      }
    },
  };
  runInNewContext(script.replace("const rxMode = false", "const rxMode = true")
    .replace("const ownerMode = false", "const ownerMode = true"), {
    window, parent, setTimeout, clearTimeout, Blob, File, URL, Uint8Array, atob, crypto,
    ResizeObserver: class { observe() {} },
    FileReader: class {
      async readAsDataURL(blob) {
        const base64 = Buffer.from(await blob.arrayBuffer()).toString("base64");
        this.result = `data:${blob.type};base64,${base64}`;
        this.onload();
      }
    },
    document: { getElementById: (id) => elements[id], querySelector: () => ({}) },
  });
  window.message({ source: parent, data: {
    jsonrpc: "2.0", method: "ui/notifications/tool-result",
    params: { _meta: { media: { size: original.length, filename, mime_type: "application/pdf" } } },
  } });
  await elements.open.click();
  window.pagehide();
  return { ...elements, requests };
}

test("browser host receives the exact original in the standard download request", async () => {
  const { save, status, requests } = await card({ host: { downloadFile: {} } });
  assert.equal(save.textContent, "Скачать оригинал");
  await save.click();
  const { method, params } = requests.at(-1);
  assert.equal(method, "ui/download-file");
  const [{ resource }] = params.contents;
  assert.equal(resource.uri, `file:///${encodeURIComponent(filename)}`);
  assert.equal(resource.mimeType, "application/pdf");
  assert.deepEqual(Buffer.from(resource.blob, "base64"), original);
  assert.match(status.textContent, /передан в Work/);
});

test("ChatGPT prepares exact bytes and opens the unchanged URL on the next click", async () => {
  const calls = [];
  const { save, status } = await card({ openai: {
    async uploadFile(file, { library }) {
      calls.push("upload");
      assert.equal(file.name, filename);
      assert.equal(file.type, "application/pdf");
      assert.equal(library, false);
      assert.deepEqual(Buffer.from(await file.arrayBuffer()), original);
      return { fileId: "fixture-id" };
    },
    getFileDownloadUrl({ fileId }) {
      assert.equal(fileId, "fixture-id");
      calls.push("url");
      return { downloadUrl: signedUrl };
    },
    openExternal({ href, redirectUrl }) {
      calls.push("open");
      assert.equal(href, signedUrl);
      assert.equal(redirectUrl, false);
    },
  } });
  await save.click();
  assert.deepEqual(calls, ["upload", "url"]);
  assert.equal(save.textContent, "Открыть файл для скачивания");
  await save.click();
  assert.deepEqual(calls, ["upload", "url", "open"]);
  assert.match(status.textContent, /передан в ChatGPT/);
  await save.click();
  assert.deepEqual(calls, ["upload", "url", "open", "url"]);
});

test("failed upload, refused URL, and failed link opening have distinct results", async () => {
  let uploads = 0;
  let downloadUrl = "https://oaiusercontent.com.invalid/file";
  const { save, status, requests } = await card({
    host: { openLinks: {} },
    openai: {
      uploadFile() {
        if (++uploads === 1) throw new Error("host upload failed");
        return { fileId: "fixture-id" };
      },
      getFileDownloadUrl: () => ({ downloadUrl }),
    },
    respondDownload: () => ({ isError: true }),
  });
  await save.click();
  assert.match(status.textContent, /не принял файл/);
  await save.click();
  assert.match(status.textContent, /не выдал подходящую ссылку/);
  assert.equal(requests.filter(({ method }) => method === "ui/open-link").length, 0);
  downloadUrl = signedUrl;
  await save.click();
  await save.click();
  assert.equal(requests.at(-1).params.url, signedUrl);
  assert.match(status.textContent, /не открыл ссылку/);
  assert.equal(uploads, 2);
});
