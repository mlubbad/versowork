// MIT-licensed Monaco Editor runtime & canonical URI model registry for VersoWork Code.
//
// Workers are bundled locally by Vite (?worker) so packaged macOS/Windows/Linux builds
// work offline under Tauri v2's `worker-src 'self' blob:` CSP with zero CDN traffic.

import type * as MonacoNS from "monaco-editor";

export interface EditorSelectionRange {
  startLine: number;
  endLine: number;
  selectedText: string;
}

export function isJsdomEnv(): boolean {
  if (typeof navigator === "undefined") return true;
  return /jsdom/i.test(navigator.userAgent || "");
}

export function canonicalWorkspaceUriString(workspaceId: string, relPath: string): string {
  const cleanWid = encodeURIComponent(workspaceId || "sandbox");
  const cleanPath = (relPath || "untitled")
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
  return `inmemory://versowork/${cleanWid}/${cleanPath}`;
}

export function monacoLanguageForPath(relPath: string): string {
  const name = (relPath.split("/").pop() || "").toLowerCase();
  if (name === "dockerfile") return "dockerfile";
  if (name === "makefile") return "shell";
  const ext = (name.split(".").pop() || "").toLowerCase();
  const map: Record<string, string> = {
    ts: "typescript",
    tsx: "typescript",
    mts: "typescript",
    cts: "typescript",
    js: "javascript",
    jsx: "javascript",
    mjs: "javascript",
    cjs: "javascript",
    py: "python",
    json: "json",
    css: "css",
    scss: "scss",
    html: "html",
    htm: "html",
    md: "markdown",
    mdx: "markdown",
    rs: "rust",
    go: "go",
    yaml: "yaml",
    yml: "yaml",
    toml: "ini",
    sh: "shell",
    bash: "shell",
    zsh: "shell",
    sql: "sql",
    xml: "xml",
    svg: "xml",
    c: "c",
    h: "c",
    cpp: "cpp",
    hpp: "cpp",
    java: "java",
    kt: "kotlin",
    swift: "swift",
    rb: "ruby",
  };
  return map[ext] ?? "plaintext";
}

let monacoPromise: Promise<typeof MonacoNS> | null = null;
let workersConfigured = false;
let themesDefined = false;

// Track live canonical models by URI string so we keep strictly ONE model per
// workspace/file URI and dispose cleanly on close/switch.
const liveModels = new Map<string, MonacoNS.editor.ITextModel>();

async function configureWorkersAndLoadMonaco(): Promise<typeof MonacoNS> {
  if (!workersConfigured && typeof window !== "undefined" && !isJsdomEnv()) {
    workersConfigured = true;
    const [
      { default: EditorWorker },
      { default: JsonWorker },
      { default: CssWorker },
      { default: HtmlWorker },
      { default: TsWorker },
    ] = await Promise.all([
      import("monaco-editor/esm/vs/editor/editor.worker?worker"),
      import("monaco-editor/esm/vs/language/json/json.worker?worker"),
      import("monaco-editor/esm/vs/language/css/css.worker?worker"),
      import("monaco-editor/esm/vs/language/html/html.worker?worker"),
      import("monaco-editor/esm/vs/language/typescript/ts.worker?worker"),
    ]);

    const g = self as unknown as {
      MonacoEnvironment?: { getWorker: (_id: string, label: string) => Worker };
    };
    g.MonacoEnvironment = {
      getWorker(_workerId: string, label: string): Worker {
        if (label === "json") return new JsonWorker();
        if (label === "css" || label === "scss" || label === "less") return new CssWorker();
        if (label === "html" || label === "handlebars" || label === "razor") return new HtmlWorker();
        if (label === "typescript" || label === "javascript") return new TsWorker();
        return new EditorWorker();
      },
    };
  }

  const monaco = (await import(
    "monaco-editor/esm/vs/editor/editor.main.js"
  )) as unknown as typeof MonacoNS;
  if (!themesDefined) {
    themesDefined = true;
    monaco.editor.defineTheme("versowork-light", {
      base: "vs",
      inherit: true,
      rules: [
        { token: "comment", foreground: "78756E" },
        { token: "keyword", foreground: "8F3F2B" },
        { token: "string", foreground: "2B6CB0" },
        { token: "number", foreground: "7C4D12" },
      ],
      colors: {
        "editor.background": "#FAF9F5",
        "editorGutter.background": "#FAF9F5",
        "editor.foreground": "#191919",
        "editorCursor.foreground": "#C08A63",
        "editorLineNumber.foreground": "#9A9384",
        "editorLineNumber.activeForeground": "#191919",
        "editor.selectionBackground": "#F2E7DB",
        "editor.inactiveSelectionBackground": "#EAE7DD",
        "editor.lineHighlightBackground": "#F0EEE6",
        "scrollbarSlider.background": "#D6D1C066",
        "scrollbarSlider.hoverBackground": "#C78F6855",
        "diffEditor.insertedTextBackground": "#4A7C5926",
        "diffEditor.removedTextBackground": "#B0402F22",
      },
    });
    monaco.editor.defineTheme("versowork-dark", {
      base: "vs-dark",
      inherit: true,
      rules: [
        { token: "comment", foreground: "8A8477" },
        { token: "keyword", foreground: "E0B28F" },
        { token: "string", foreground: "9AC4B5" },
        { token: "number", foreground: "E4B46C" },
      ],
      colors: {
        "editor.background": "#191919",
        "editorGutter.background": "#191919",
        "editor.foreground": "#F0EEE6",
        "editorCursor.foreground": "#D4A27F",
        "editorLineNumber.foreground": "#6F685C",
        "editorLineNumber.activeForeground": "#F0EEE6",
        "editor.selectionBackground": "#38342F",
        "editor.inactiveSelectionBackground": "#2A2825",
        "editor.lineHighlightBackground": "#22201E",
        "scrollbarSlider.background": "#403C3688",
        "scrollbarSlider.hoverBackground": "#D4A27F55",
        "diffEditor.insertedTextBackground": "#82B39428",
        "diffEditor.removedTextBackground": "#E88A7D24",
      },
    });
  }
  return monaco;
}

export function loadMonaco(): Promise<typeof MonacoNS> {
  if (!monacoPromise) {
    monacoPromise = configureWorkersAndLoadMonaco();
  }
  return monacoPromise;
}

export function getOrCreateCanonicalModel(
  monaco: typeof MonacoNS,
  workspaceId: string,
  relPath: string,
  content: string,
): MonacoNS.editor.ITextModel {
  const uriStr = canonicalWorkspaceUriString(workspaceId, relPath);
  const existing = liveModels.get(uriStr);
  const lang = monacoLanguageForPath(relPath);
  if (existing && !existing.isDisposed()) {
    if (existing.getValue() !== content) {
      existing.setValue(content);
    }
    monaco.editor.setModelLanguage(existing, lang);
    return existing;
  }
  const uri = monaco.Uri.parse(uriStr);
  const stray = monaco.editor.getModel(uri);
  if (stray && !stray.isDisposed()) {
    if (stray.getValue() !== content) stray.setValue(content);
    liveModels.set(uriStr, stray);
    return stray;
  }
  const created = monaco.editor.createModel(content, lang, uri);
  liveModels.set(uriStr, created);
  return created;
}

export function disposeCanonicalModel(workspaceId: string, relPath: string): void {
  const uriStr = canonicalWorkspaceUriString(workspaceId, relPath);
  const model = liveModels.get(uriStr);
  if (model && !model.isDisposed()) {
    model.dispose();
  }
  liveModels.delete(uriStr);
}

export function disposeWorkspaceModels(workspaceId: string): void {
  const prefix = `inmemory://versowork/${encodeURIComponent(workspaceId || "sandbox")}/`;
  for (const [uriStr, model] of Array.from(liveModels.entries())) {
    if (uriStr.startsWith(prefix)) {
      if (!model.isDisposed()) model.dispose();
      liveModels.delete(uriStr);
    }
  }
}

export function activeLiveModelCount(): number {
  let count = 0;
  for (const [k, m] of Array.from(liveModels.entries())) {
    if (m.isDisposed()) {
      liveModels.delete(k);
    } else {
      count += 1;
    }
  }
  return count;
}
