import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { runInNewContext } from "node:vm";

const html = await readFile(new URL("../app/api/saved_media_viewer.html", import.meta.url), "utf8");
const script = html.split("<script>")[1].split("</script>")[0];
const original = Buffer.from("%PDF-1.7\nGate media regression fixture\n");
const filename = "Контрольный файл.pdf";
const signedUrl = "https://files.oaiusercontent.com/file?sig=a%2fb%2B&se=1";
const originalBlock = {
  structuredContent: { offset: 0, size: original.length },
  _meta: { base64: original.toString("base64") },
};

async function card({
  host = {}, openai, respondDownload, block = originalBlock, rpcError, webCrypto = crypto, browserURL = URL,
} = {}) {
  const elements = Object.fromEntries(["status", "player", "open", "save"].map((id) => [id, {
    addEventListener(name, callback) { this[name] = callback; },
  }]));
  const requests = [];
  const window = { openai, addEventListener(method, listener) { this[method] = listener; } };
  const parent = {
    postMessage(request) {
      if (!request.id) return;
      requests.push(request);
      const reply = (result, error) => window.message({ source: parent, data: {
        jsonrpc: "2.0", id: request.id, result, error,
      } });
      switch (request.method) {
        case "ui/initialize":
          reply({ hostCapabilities: host });
          break;
        case "tools/call":
          reply(block, rpcError);
          break;
        default:
          reply(respondDownload?.());
      }
    },
  };
  runInNewContext(script.replace("const rxMode = false", "const rxMode = true")
    .replace("const ownerMode = false", "const ownerMode = true"), {
    window, parent, setTimeout, clearTimeout, Blob, File, URL: browserURL, Uint8Array, atob, crypto: webCrypto,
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
  assert.match(status.textContent, /домен временной ссылки не разрешён/);
  assert.equal(requests.filter(({ method }) => method === "ui/open-link").length, 0);
  downloadUrl = signedUrl;
  await save.click();
  await save.click();
  assert.equal(requests.at(-1).params.url, signedUrl);
  assert.match(status.textContent, /не открыл ссылку/);
  assert.equal(uploads, 2);
});

test("the card identifies download URL failures without exposing the URL or host error", async () => {
  const signedMarker = "private-signature";
  const cases = [
    [async () => { throw new Error(signedMarker); }, /запрос временной ссылки завершился ошибкой/],
    [() => null, /ответ без временной ссылки/],
    [() => ({ downloadUrl: "" }), /ответ без временной ссылки/],
    [() => ({ downloadUrl: 17 }), /ответ без временной ссылки/],
    [() => ({ downloadUrl: signedMarker }), /временную ссылку в неверном формате/],
    [
      () => ({ downloadUrl: `https://[fd00::1]/file?sig=${signedMarker}` }),
      /^Карточка отклонила ссылку: домен временной ссылки не разрешён\.$/,
    ],
  ];
  for (const unsafeUrl of [
    "http://files.oaiusercontent.com/file",
    "https://files.oaiusercontent.com:8080/file",
    "https://user@files.oaiusercontent.com/file",
  ]) {
    cases.push([() => ({ downloadUrl: `${unsafeUrl}?sig=${signedMarker}` }), /небезопасных параметров/]);
  }
  cases.push([
    () => ({ downloadUrl: `https://files.oaiusercontent.com.invalid/file?sig=${signedMarker}` }),
    /домен временной ссылки не разрешён/,
  ]);
  for (const [getFileDownloadUrl, expected] of cases) {
    const { save, status, requests } = await card({
      host: { openLinks: {} },
      openai: { uploadFile: () => ({ fileId: "fixture-id" }), getFileDownloadUrl },
    });
    await save.click();
    assert.match(status.textContent, expected);
    assert.equal(status.textContent.includes(signedMarker), false);
    assert.equal(save.textContent, "Подготовить скачивание");
    assert.equal(requests.some(({ method }) => method === "ui/open-link"), false);
  }
});

test("an unconfigured download origin reveals its DNS hostname without opening the link", async () => {
  const hostname = "fixture-account.blob.core.windows.net";
  const url = `https://${hostname}/fixture-path/fixture.pdf?sig=fixture-signature#fixture-fragment`;
  const { save, status, requests } = await card({
    host: { openLinks: {} },
    openai: {
      uploadFile: () => ({ fileId: "fixture-id" }),
      getFileDownloadUrl: () => ({ downloadUrl: url }),
    },
  });
  await save.click();
  assert.equal(status.textContent,
    `Карточка отклонила ссылку: домен временной ссылки не разрешён (${hostname}).`);
  assert.equal(save.textContent, "Подготовить скачивание");
  assert.equal(requests.some(({ method }) => method === "ui/open-link"), false);
});

test("PDF remains downloadable when the client cannot hash or create a preview URL", async () => {
  class DocumentURL extends URL {
    static createObjectURL() { throw new Error("blob URL unavailable"); }
  }
  const { open, save, status, requests } = await card({
    host: { downloadFile: {} }, webCrypto: null, browserURL: DocumentURL,
  });
  assert.equal(open.hidden, true);
  assert.equal(save.hidden, false);
  assert.match(status.textContent, /SHA-256 недоступен/);
  await save.click();
  const { method, params } = requests.at(-1);
  assert.equal(method, "ui/download-file");
  assert.deepEqual(Buffer.from(params.contents[0].resource.blob, "base64"), original);
});

test("the card distinguishes a rejected request, missing bytes and invalid bytes", async () => {
  for (const [response, expected] of [
    [{ rpcError: { code: -32000, message: "host refused" } }, /отклонил запрос/],
    [{ block: { ...originalBlock, isError: true,
      structuredContent: { error: "rx_worker_unavailable" } } }, /RU-исполнителем/],
    [{ block: { structuredContent: originalBlock.structuredContent } }, /не содержит байтов/],
    [{ block: { ...originalBlock, _meta: { base64: "?" } } }, /байты оригинала не прошли проверку/],
  ]) {
    const { open, save, status } = await card({ host: { downloadFile: {} }, ...response });
    assert.equal(open.disabled, false);
    assert.notEqual(open.hidden, true);
    assert.notEqual(save.hidden, false);
    assert.match(status.textContent, expected);
  }
});
