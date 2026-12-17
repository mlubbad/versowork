import { useEffect, useRef } from "react";
import type * as MonacoNS from "monaco-editor";

import {
  type EditorSelectionRange,
  getOrCreateCanonicalModel,
  isJsdomEnv,
  loadMonaco,
  monacoLanguageForPath,
} from "./monacoRuntime";

export function MonacoCodeEditor({
  workspaceId,
  path,
  value,
  readOnly = false,
  dark = false,
  revealLine,
  onChange,
  onSelectionChange,
  onSaveShortcut,
  onAttachSelectionShortcut,
  onQuickOpenShortcut,
}: {
  workspaceId: string;
  path: string;
  value: string;
  readOnly?: boolean;
  dark?: boolean;
  revealLine?: number | null;
  onChange: (next: string) => void;
  onSelectionChange?: (range: EditorSelectionRange) => void;
  onSaveShortcut?: () => void;
  onAttachSelectionShortcut?: () => void;
  onQuickOpenShortcut?: () => void;
}) {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const editorRef = useRef<MonacoNS.editor.IStandaloneCodeEditor | null>(null);
  const suppressRef = useRef(false);

  const cbRef = useRef({
    onChange,
    onSelectionChange,
    onSaveShortcut,
    onAttachSelectionShortcut,
    onQuickOpenShortcut,
  });
  cbRef.current = {
    onChange,
    onSelectionChange,
    onSaveShortcut,
    onAttachSelectionShortcut,
    onQuickOpenShortcut,
  };

  useEffect(() => {
    if (isJsdomEnv()) return;
    let cancelled = false;
    let contentSub: MonacoNS.IDisposable | null = null;
    let selSub: MonacoNS.IDisposable | null = null;
    let ro: ResizeObserver | null = null;

    void loadMonaco().then((monaco) => {
      if (cancelled || !hostRef.current) return;
      const model = getOrCreateCanonicalModel(monaco, workspaceId, path, value);
      const editor = monaco.editor.create(hostRef.current, {
        model,
        theme: dark ? "versowork-dark" : "versowork-light",
        readOnly,
        automaticLayout: true,
        minimap: { enabled: false },
        fontSize: 13,
        lineHeight: 20,
        fontFamily:
          "ui-monospace, 'SF Mono', SFMono-Regular, Menlo, Monaco, Consolas, monospace",
        scrollBeyondLastLine: false,
        smoothScrolling: true,
        padding: { top: 12, bottom: 12 },
        renderLineHighlight: "line",
        tabSize: 2,
      });
      editorRef.current = editor;

      contentSub = editor.onDidChangeModelContent(() => {
        if (suppressRef.current) return;
        const m = editor.getModel();
        if (m) cbRef.current.onChange(m.getValue());
      });

      selSub = editor.onDidChangeCursorSelection((ev) => {
        const m = editor.getModel();
        if (!m || !cbRef.current.onSelectionChange) return;
        const s = ev.selection;
        const startLine = Math.min(s.startLineNumber, s.endLineNumber);
        const endLine = Math.max(s.startLineNumber, s.endLineNumber);
        cbRef.current.onSelectionChange({
          startLine,
          endLine,
          selectedText: m.getValueInRange(s),
        });
      });

      editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, () => {
        cbRef.current.onSaveShortcut?.();
      });
      editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyL, () => {
        cbRef.current.onAttachSelectionShortcut?.();
      });
      editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyP, () => {
        cbRef.current.onQuickOpenShortcut?.();
      });

      if (typeof ResizeObserver !== "undefined" && hostRef.current) {
        ro = new ResizeObserver(() => editor.layout());
        ro.observe(hostRef.current);
      }
    });

    return () => {
      cancelled = true;
      ro?.disconnect();
      contentSub?.dispose();
      selSub?.dispose();
      if (editorRef.current) {
        editorRef.current.dispose();
        editorRef.current = null;
      }
    };
    // Editor instance persists across value edits; model swaps happen in the effect below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Swap or sync canonical model when workspaceId / path / external value changes
  useEffect(() => {
    if (isJsdomEnv()) return;
    const editor = editorRef.current;
    if (!editor) return;
    void loadMonaco().then((monaco) => {
      if (!editorRef.current) return;
      const current = editorRef.current.getModel();
      suppressRef.current = true;
      try {
        const target = getOrCreateCanonicalModel(monaco, workspaceId, path, value);
        if (current !== target) {
          editorRef.current.setModel(target);
        } else if (target.getValue() !== value) {
          const pos = editorRef.current.getPosition();
          target.setValue(value);
          if (pos) editorRef.current.setPosition(pos);
        }
      } finally {
        suppressRef.current = false;
      }
    });
  }, [workspaceId, path, value]);

  useEffect(() => {
    if (isJsdomEnv() || !editorRef.current) return;
    editorRef.current.updateOptions({ readOnly });
  }, [readOnly]);

  useEffect(() => {
    if (isJsdomEnv()) return;
    void loadMonaco().then((monaco) => {
      monaco.editor.setTheme(dark ? "versowork-dark" : "versowork-light");
    });
  }, [dark]);

  useEffect(() => {
    if (isJsdomEnv() || !editorRef.current || !revealLine || revealLine < 1) return;
    editorRef.current.revealLineInCenter(revealLine);
    editorRef.current.setPosition({ lineNumber: revealLine, column: 1 });
  }, [revealLine, path]);

  if (isJsdomEnv()) {
    return (
      <textarea
        data-testid="monaco-fallback-editor"
        aria-label={`Editor for ${path}`}
        className="vw-monaco-fallback"
        value={value}
        readOnly={readOnly}
        onChange={(e) => onChange(e.target.value)}
        onSelect={(e) => {
          const el = e.currentTarget;
          const beforeStart = el.value.slice(0, el.selectionStart);
          const beforeEnd = el.value.slice(0, el.selectionEnd);
          const startLine = beforeStart.split("\n").length;
          const endLine = Math.max(startLine, beforeEnd.split("\n").length);
          onSelectionChange?.({
            startLine,
            endLine,
            selectedText: el.value.slice(el.selectionStart, el.selectionEnd),
          });
        }}
        onKeyDown={(e) => {
          if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
            e.preventDefault();
            onSaveShortcut?.();
          } else if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "l") {
            e.preventDefault();
            onAttachSelectionShortcut?.();
          } else if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "p") {
            e.preventDefault();
            onQuickOpenShortcut?.();
          }
        }}
      />
    );
  }

  return <div ref={hostRef} className="vw-monaco-host" data-testid="monaco-editor-host" />;
}

export function MonacoDiffSurface({
  path,
  original,
  modified,
  inline = false,
  dark = false,
}: {
  path: string;
  original: string;
  modified: string;
  inline?: boolean;
  dark?: boolean;
}) {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const diffRef = useRef<MonacoNS.editor.IStandaloneDiffEditor | null>(null);
  const modelsRef = useRef<{
    orig: MonacoNS.editor.ITextModel;
    mod: MonacoNS.editor.ITextModel;
  } | null>(null);

  useEffect(() => {
    if (isJsdomEnv()) return;
    let cancelled = false;
    let ro: ResizeObserver | null = null;

    void loadMonaco().then((monaco) => {
      if (cancelled || !hostRef.current) return;
      monaco.editor.setTheme(dark ? "versowork-dark" : "versowork-light");
      const lang = monacoLanguageForPath(path);
      const origModel = monaco.editor.createModel(original, lang);
      const modModel = monaco.editor.createModel(modified, lang);
      modelsRef.current = { orig: origModel, mod: modModel };

      const diffEditor = monaco.editor.createDiffEditor(hostRef.current, {
        readOnly: true,
        renderSideBySide: !inline,
        automaticLayout: true,
        minimap: { enabled: false },
        fontSize: 12.5,
        lineHeight: 19,
        scrollBeyondLastLine: false,
        fontFamily:
          "ui-monospace, 'SF Mono', SFMono-Regular, Menlo, Monaco, Consolas, monospace",
      });
      diffEditor.setModel({ original: origModel, modified: modModel });
      diffRef.current = diffEditor;

      if (typeof ResizeObserver !== "undefined" && hostRef.current) {
        ro = new ResizeObserver(() => diffEditor.layout());
        ro.observe(hostRef.current);
      }
    });

    return () => {
      cancelled = true;
      ro?.disconnect();
      if (diffRef.current) {
        diffRef.current.dispose();
        diffRef.current = null;
      }
      if (modelsRef.current) {
        modelsRef.current.orig.dispose();
        modelsRef.current.mod.dispose();
        modelsRef.current = null;
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (isJsdomEnv() || !modelsRef.current) return;
    const { orig, mod } = modelsRef.current;
    if (!orig.isDisposed() && orig.getValue() !== original) orig.setValue(original);
    if (!mod.isDisposed() && mod.getValue() !== modified) mod.setValue(modified);
    void loadMonaco().then((monaco) => {
      const lang = monacoLanguageForPath(path);
      if (!orig.isDisposed()) monaco.editor.setModelLanguage(orig, lang);
      if (!mod.isDisposed()) monaco.editor.setModelLanguage(mod, lang);
    });
  }, [path, original, modified]);

  useEffect(() => {
    if (isJsdomEnv() || !diffRef.current) return;
    diffRef.current.updateOptions({ renderSideBySide: !inline });
  }, [inline]);

  useEffect(() => {
    if (isJsdomEnv()) return;
    void loadMonaco().then((monaco) => {
      monaco.editor.setTheme(dark ? "versowork-dark" : "versowork-light");
    });
  }, [dark]);

  if (isJsdomEnv()) {
    return (
      <div data-testid="monaco-fallback-diff" className="vw-monaco-diff-fallback">
        <pre data-testid="diff-original">{original}</pre>
        <pre data-testid="diff-modified">{modified}</pre>
      </div>
    );
  }

  return <div ref={hostRef} className="vw-monaco-diff-host" data-testid="monaco-diff-host" />;
}
