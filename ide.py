import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"


def resolve_python_executable() -> str:
    venv_python = BASE_DIR / "venv" / "bin" / "python"
    if venv_python.exists():
        return str(venv_python)
    return sys.executable


PYTHON_BIN = resolve_python_executable()


PRESETS: list[dict[str, Any]] = [
    {
        "id": "sigaa_turmas",
        "group": "Extratores SIGAA",
        "title": "Raspagem de Turmas (SIGAA)",
        "description": "Raspa turmas abertas por departamento via Selenium (agora extraindo múltiplos docentes por turma).",
        "script": "src/extractors/sigaa/seed/get_classes.py",
        "fields": [
            {"name": "limit_depts", "label": "Limite de Deptos (--limit-depts)", "type": "number", "placeholder": "Ex: 3 (vazio = todos)"},
            {"name": "depts", "label": "Departamentos (--depts)", "type": "text", "placeholder": "Ex: CIC MAT FCE"},
            {"name": "headless", "label": "Modo Headless", "type": "bool", "default": True},
        ],
    },
    {
        "id": "sigaa_docentes",
        "group": "Extratores SIGAA",
        "title": "Pipeline Completo SIGAA (main.py)",
        "description": "Executa orquestrador SIGAA (docentes, turmas e limpeza).",
        "script": "main.py",
        "base_args": ["--source", "sigaa"],
        "fields": [
            {"name": "scrape_sigaa", "label": "Raspar Docentes (--scrape-sigaa)", "type": "flag", "flag": "--scrape-sigaa", "default": False},
            {"name": "scrape_classes", "label": "Raspar Turmas (--scrape-classes)", "type": "flag", "flag": "--scrape-classes", "default": True},
            {"name": "limit_depts", "label": "Limite de Deptos (--limit-depts)", "type": "number", "placeholder": "Ex: 5"},
            {"name": "limit", "label": "Limite de Registros (--limit)", "type": "number", "placeholder": "Opcional"},
            {"name": "skip_scrape", "label": "Pular Rede (--skip-scrape)", "type": "flag", "flag": "--skip-scrape", "default": False},
        ],
    },
    {
        "id": "sigaa_departamentos",
        "group": "Extratores SIGAA",
        "title": "Seed Departamentos",
        "description": "Atualiza a lista de departamentos do SIGAA.",
        "script": "src/extractors/sigaa/seed/get_departamentos.py",
        "fields": [],
    },
    {
        "id": "sigaa_materias",
        "group": "Extratores SIGAA",
        "title": "Seed Matérias",
        "description": "Extrai catálogo de disciplinas por departamento.",
        "script": "src/extractors/sigaa/seed/get_materias.py",
        "fields": [],
    },
    {
        "id": "sigaa_cleaner",
        "group": "Transformação & Limpeza",
        "title": "Higienizar Docentes e Turmas",
        "description": "Normaliza docentes e turmas (gera data/processed/sigaa_turmas.json com array docentes).",
        "script": "src/transformers/sigaa_cleaner.py",
        "fields": [],
    },
    {
        "id": "loader_turmas",
        "group": "Banco de Dados (PostgreSQL)",
        "title": "Carregar Turmas no Banco",
        "description": "Faz upsert em turmas e sincroniza a tabela N:N turmas_professores.",
        "script": "src/loaders/postgres_loader.py",
        "base_args": ["--turmas"],
        "fields": [
            {"name": "semestre", "label": "Semestre (--semestre)", "type": "text", "default": "2026.2"},
            {"name": "file", "label": "Arquivo JSON (--file)", "type": "text", "placeholder": "Padrão: sigaa_turmas.json"},
        ],
    },
    {
        "id": "loader_all",
        "group": "Banco de Dados (PostgreSQL)",
        "title": "Carregar Tudo no Banco",
        "description": "Executa carga completa (campi, departamentos, matérias, professores e turmas).",
        "script": "main.py",
        "base_args": ["--source", "db", "--load-db"],
        "fields": [
            {"name": "limit", "label": "Limite de Registros (--limit)", "type": "number", "placeholder": "Opcional"},
        ],
    },
    {
        "id": "run_tests",
        "group": "Qualidade",
        "title": "Executar Testes (pytest)",
        "description": "Roda a suíte de testes unitários do pipeline.",
        "script": "-m",
        "base_args": ["pytest", "-v"],
        "fields": [],
    },
]


class ProcessManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.process: subprocess.Popen[str] | None = None
        self.logs: list[str] = []
        self.command_str: str = ""
        self.status: str = "idle"  # idle | running | success | error | stopped
        self.exit_code: int | None = None
        self.started_at: float | None = None

    def _append_log(self, line: str) -> None:
        with self._lock:
            self.logs.append(line.rstrip("\n"))
            if len(self.logs) > 4000:
                self.logs = self.logs[-3000:]

    def start(self, cmd: list[str]) -> tuple[bool, str]:
        with self._lock:
            if self.process is not None and self.process.poll() is None:
                return False, "Já existe um processo em execução. Pare-o antes de iniciar outro."

            self.logs = [f"$ {' '.join(cmd)}", ""]
            self.command_str = " ".join(cmd)
            self.status = "running"
            self.exit_code = None
            self.started_at = time.time()

            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"

            self.process = subprocess.Popen(
                cmd,
                cwd=str(BASE_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
                start_new_session=True,
            )

        threading.Thread(target=self._reader_loop, daemon=True).start()
        return True, "Processo iniciado."

    def _reader_loop(self) -> None:
        proc = self.process
        if not proc or not proc.stdout:
            return
        try:
            for line in proc.stdout:
                self._append_log(line)
        finally:
            code = proc.wait()
            with self._lock:
                self.exit_code = code
                if self.status != "stopped":
                    self.status = "success" if code == 0 else "error"
                self._append_log("")
                self._append_log(f"[Finalizado com código {code}]")

    def stop(self) -> tuple[bool, str]:
        with self._lock:
            proc = self.process
            if proc is None or proc.poll() is not None:
                return False, "Nenhum processo em execução."
            self.status = "stopped"
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                proc.terminate()
            self.logs.append("[Processo interrompido pelo usuário]")
            return True, "Sinal de parada enviado."

    def snapshot(self, offset: int = 0) -> dict[str, Any]:
        with self._lock:
            running = self.process is not None and self.process.poll() is None
            return {
                "running": running,
                "status": self.status,
                "exit_code": self.exit_code,
                "command": self.command_str,
                "total_lines": len(self.logs),
                "lines": self.logs[offset:],
            }


MANAGER = ProcessManager()


def build_command_from_payload(payload: dict[str, Any]) -> list[str]:
    preset_id = payload.get("preset_id")
    custom_args = (payload.get("custom_args") or "").strip()

    if preset_id == "custom":
        parts = custom_args.split()
        if not parts:
            raise ValueError("Informe o comando para execução.")
        return [PYTHON_BIN, *parts]

    preset = next((p for p in PRESETS if p["id"] == preset_id), None)
    if not preset:
        raise ValueError("Preset não encontrado.")

    cmd = [PYTHON_BIN, preset["script"], *preset.get("base_args", [])]
    params = payload.get("params") or {}

    for field in preset.get("fields", []):
        name = field["name"]
        ftype = field["type"]
        val = params.get(name)

        if ftype == "flag":
            if val:
                cmd.append(field["flag"])
        elif ftype == "bool":
            if name == "headless" and val is False:
                cmd.append("--no-headless")
        elif ftype == "number":
            if val is not None and str(val).strip() != "":
                flag_name = f"--{name.replace('_', '-')}"
                cmd.extend([flag_name, str(int(val))])
        elif ftype == "text":
            if val is not None and str(val).strip() != "":
                flag_name = f"--{name.replace('_', '-')}"
                if name == "depts":
                    cmd.extend([flag_name, *str(val).strip().split()])
                else:
                    cmd.extend([flag_name, str(val).strip()])

    if custom_args:
        cmd.extend(custom_args.split())
    return cmd


def list_json_files() -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    if not DATA_DIR.exists():
        return files
    for p in sorted(DATA_DIR.rglob("*.json")):
        rel = str(p.relative_to(BASE_DIR))
        size_kb = round(p.stat().st_size / 1024, 1)
        files.append({"path": rel, "size_kb": size_kb})
    return files


def inspect_json_file(rel_path: str, query: str = "", only_multi: bool = False, limit: int = 40) -> dict[str, Any]:
    target = (BASE_DIR / rel_path).resolve()
    if not str(target).startswith(str(DATA_DIR.resolve())) or not target.exists():
        raise FileNotFoundError("Arquivo não encontrado em data/.")

    with open(target, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list):
        return {"total": 1, "filtered": 1, "items": [data]}

    items = data
    if only_multi:
        items = [
            row for row in items
            if isinstance(row, dict)
            and isinstance(row.get("docentes"), list)
            and len(row["docentes"]) > 1
        ]

    if query:
        q = query.lower()
        items = [row for row in items if q in json.dumps(row, ensure_ascii=False).lower()]

    return {
        "total": len(data),
        "filtered": len(items),
        "items": items[:limit],
    }


HTML_PAGE = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>UnBook Scraper IDE</title>
  <style>
    :root {
      --bg: #0f172a;
      --panel: #1e293b;
      --panel-alt: #0b1220;
      --border: #334155;
      --text: #f8fafc;
      --muted: #94a3b8;
      --green: #009a5e;
      --blue: #2356f6;
      --red: #ef4444;
      --yellow: #f1c321;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, sans-serif;
      background: var(--bg);
      color: var(--text);
      display: flex;
      height: 100vh;
      overflow: hidden;
    }
    .sidebar {
      width: 300px;
      background: var(--panel-alt);
      border-right: 1px solid var(--border);
      padding: 18px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      padding-bottom: 12px;
      border-bottom: 1px solid var(--border);
    }
    .brand-badge {
      background: var(--green);
      color: #fff;
      font-weight: 900;
      font-size: 11px;
      padding: 4px 8px;
      border-radius: 5px;
      letter-spacing: .5px;
    }
    .group-title {
      font-size: 11px;
      font-weight: 800;
      text-transform: uppercase;
      color: var(--muted);
      letter-spacing: .8px;
      margin: 8px 0 6px;
    }
    .preset-btn {
      width: 100%;
      text-align: left;
      background: var(--panel);
      border: 1px solid var(--border);
      color: var(--text);
      padding: 10px 12px;
      border-radius: 8px;
      cursor: pointer;
      margin-bottom: 6px;
      transition: border-color .15s, background .15s;
    }
    .preset-btn:hover { border-color: #60a5fa; }
    .preset-btn.active { border-color: var(--green); background: rgba(0,154,94,.16); }
    .preset-btn strong { display: block; font-size: 13px; }
    .preset-btn span { font-size: 11px; color: var(--muted); }
    .main {
      flex: 1;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 12px 20px;
      background: var(--panel-alt);
      border-bottom: 1px solid var(--border);
      gap: 12px;
    }
    .tabs { display: flex; gap: 8px; }
    .tab-btn {
      background: transparent;
      border: 1px solid var(--border);
      color: var(--muted);
      padding: 7px 14px;
      border-radius: 6px;
      font-weight: 700;
      cursor: pointer;
    }
    .tab-btn.active { background: var(--blue); color: #fff; border-color: var(--blue); }
    .status-pill {
      font-size: 12px;
      font-weight: 800;
      padding: 5px 12px;
      border-radius: 999px;
      background: #1e293b;
      border: 1px solid var(--border);
    }
    .status-running { background: rgba(35,86,246,.22); border-color: var(--blue); color: #93c5fd; }
    .status-success { background: rgba(0,154,94,.22); border-color: var(--green); color: #6ee7b7; }
    .status-error { background: rgba(239,68,68,.22); border-color: var(--red); color: #fca5a5; }
    .workspace {
      flex: 1;
      display: flex;
      flex-direction: column;
      padding: 18px 20px;
      gap: 16px;
      overflow: hidden;
    }
    .config-card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px;
    }
    .config-header {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 16px;
      margin-bottom: 12px;
    }
    .config-header h2 { margin: 0 0 4px; font-size: 18px; }
    .config-header p { margin: 0; font-size: 13px; color: var(--muted); }
    .fields-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 12px;
      margin-bottom: 12px;
    }
    .field label { display: block; font-size: 11px; font-weight: 700; color: var(--muted); margin-bottom: 4px; }
    .field input[type="text"], .field input[type="number"], select {
      width: 100%;
      padding: 8px 10px;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--text);
      font-size: 13px;
    }
    .checkbox-row {
      display: flex;
      align-items: center;
      gap: 8px;
      padding-top: 18px;
      font-size: 13px;
      font-weight: 600;
    }
    .cmd-bar {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }
    .cmd-preview {
      flex: 1;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      padding: 9px 12px;
      border-radius: 6px;
      color: #a5f3fc;
      overflow-x: auto;
      white-space: nowrap;
    }
    .btn {
      border: none;
      border-radius: 6px;
      padding: 9px 16px;
      font-weight: 800;
      font-size: 13px;
      cursor: pointer;
    }
    .btn-run { background: var(--green); color: #fff; }
    .btn-stop { background: var(--red); color: #fff; }
    .btn-ghost { background: var(--panel-alt); color: var(--text); border: 1px solid var(--border); }
    .terminal {
      flex: 1;
      background: #020617;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12.5px;
      line-height: 1.5;
      overflow-y: auto;
      white-space: pre-wrap;
      color: #e2e8f0;
    }
    .inspector-wrap {
      display: none;
      flex: 1;
      flex-direction: column;
      gap: 12px;
      overflow: hidden;
    }
    .inspector-controls {
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
      align-items: center;
    }
    .json-output {
      flex: 1;
      background: #020617;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px;
      overflow-y: auto;
      font-family: ui-monospace, monospace;
      font-size: 12px;
      white-space: pre-wrap;
    }
  </style>
</head>
<body>
  <aside class="sidebar">
    <div class="brand">
      <span class="brand-badge">UNBOOK IDE</span>
      <strong>Pipeline & Scrappers</strong>
    </div>
    <div id="presets-list"></div>
  </aside>

  <main class="main">
    <header class="topbar">
      <div class="tabs">
        <button class="tab-btn active" onclick="switchTab('runner')">Console de Execução</button>
        <button class="tab-btn" onclick="switchTab('inspector')">Inspetor de Dados (JSON)</button>
      </div>
      <span id="status-pill" class="status-pill">Pronto</span>
    </header>

    <section class="workspace">
      <div id="runner-view" style="display:flex; flex-direction:column; gap:14px; flex:1; overflow:hidden;">
        <div class="config-card">
          <div class="config-header">
            <div>
              <h2 id="preset-title">Selecione um script</h2>
              <p id="preset-desc"></p>
            </div>
          </div>
          <div id="fields-grid" class="fields-grid"></div>
          <div class="cmd-bar">
            <div id="cmd-preview" class="cmd-preview"></div>
            <button class="btn btn-run" onclick="runCurrent()">▶ Executar</button>
            <button class="btn btn-stop" onclick="stopCurrent()">■ Parar</button>
            <button class="btn btn-ghost" onclick="clearLogs()">Limpar</button>
          </div>
        </div>
        <div id="terminal" class="terminal">Aguardando execução...</div>
      </div>

      <div id="inspector-view" class="inspector-wrap">
        <div class="inspector-controls">
          <select id="file-select" style="max-width:340px;" onchange="loadInspection()"></select>
          <input id="inspect-query" type="text" placeholder="Filtrar (ex: FCE0034 ou BONINI)..." style="max-width:280px;" onkeyup="if(event.key==='Enter') loadInspection()" />
          <label style="font-size:12px; display:flex; align-items:center; gap:6px;">
            <input id="only-multi" type="checkbox" onchange="loadInspection()" /> Apenas múltiplos docentes
          </label>
          <button class="btn btn-run" onclick="loadInspection()">Buscar</button>
          <span id="inspect-stats" style="font-size:12px; color:#94a3b8;"></span>
        </div>
        <pre id="json-output" class="json-output">Selecione um arquivo JSON acima.</pre>
      </div>
    </section>
  </main>

  <script>
    let presets = [];
    let activePreset = null;
    let logOffset = 0;

    async function init() {
      const res = await fetch('/api/presets');
      presets = await res.json();
      renderPresets();
      if (presets.length) selectPreset(presets[0].id);
      setInterval(pollStatus, 600);
      loadFilesList();
    }

    function renderPresets() {
      const container = document.getElementById('presets-list');
      const groups = {};
      presets.forEach(p => {
        if (!groups[p.group]) groups[p.group] = [];
        groups[p.group].push(p);
      });
      container.innerHTML = Object.entries(groups).map(([group, items]) => `
        <div class="group-title">${group}</div>
        ${items.map(p => `
          <button id="btn-${p.id}" class="preset-btn" onclick="selectPreset('${p.id}')">
            <strong>${p.title}</strong>
            <span>${p.script}</span>
          </button>
        `).join('')}
      `).join('');
    }

    function selectPreset(id) {
      activePreset = presets.find(p => p.id === id);
      document.querySelectorAll('.preset-btn').forEach(b => b.classList.remove('active'));
      const btn = document.getElementById('btn-' + id);
      if (btn) btn.classList.add('active');

      document.getElementById('preset-title').textContent = activePreset.title;
      document.getElementById('preset-desc').textContent = activePreset.description;

      const grid = document.getElementById('fields-grid');
      const fieldsHtml = (activePreset.fields || []).map(f => {
        if (f.type === 'flag' || f.type === 'bool') {
          const checked = f.default ? 'checked' : '';
          return `<div class="field checkbox-row"><input type="checkbox" id="f-${f.name}" ${checked} onchange="updatePreview()" /> <label for="f-${f.name}" style="margin:0">${f.label}</label></div>`;
        }
        return `<div class="field"><label>${f.label}</label><input type="${f.type}" id="f-${f.name}" value="${f.default || ''}" placeholder="${f.placeholder || ''}" oninput="updatePreview()" /></div>`;
      }).join('');

      grid.innerHTML = fieldsHtml + `<div class="field"><label>Flags Extras (opcional)</label><input type="text" id="f-custom_args" placeholder="Ex: --limit 10" oninput="updatePreview()" /></div>`;
      updatePreview();
    }

    function collectPayload() {
      const params = {};
      (activePreset.fields || []).forEach(f => {
        const el = document.getElementById('f-' + f.name);
        if (!el) return;
        params[f.name] = (f.type === 'flag' || f.type === 'bool') ? el.checked : el.value;
      });
      return {
        preset_id: activePreset.id,
        params,
        custom_args: document.getElementById('f-custom_args')?.value || ''
      };
    }

    async function updatePreview() {
      const res = await fetch('/api/preview', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(collectPayload())
      });
      const data = await res.json();
      document.getElementById('cmd-preview').textContent = data.command || '';
    }

    async function runCurrent() {
      logOffset = 0;
      document.getElementById('terminal').textContent = '';
      const res = await fetch('/api/run', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(collectPayload())
      });
      if (!res.ok) {
        const err = await res.json();
        alert(err.error || 'Erro ao iniciar');
      }
    }

    async function stopCurrent() {
      await fetch('/api/stop', { method: 'POST' });
    }

    function clearLogs() {
      document.getElementById('terminal').textContent = '';
    }

    async function pollStatus() {
      const res = await fetch('/api/status?offset=' + logOffset);
      const data = await res.json();
      if (data.lines && data.lines.length) {
        const term = document.getElementById('terminal');
        term.textContent += (term.textContent ? '\\n' : '') + data.lines.join('\\n');
        term.scrollTop = term.scrollHeight;
        logOffset = data.total_lines;
      }
      const pill = document.getElementById('status-pill');
      pill.className = 'status-pill';
      if (data.status === 'running') { pill.classList.add('status-running'); pill.textContent = 'Executando...'; }
      else if (data.status === 'success') { pill.classList.add('status-success'); pill.textContent = 'Concluído (OK)'; }
      else if (data.status === 'error') { pill.classList.add('status-error'); pill.textContent = 'Erro (' + data.exit_code + ')'; }
      else if (data.status === 'stopped') { pill.textContent = 'Interrompido'; }
      else { pill.textContent = 'Pronto'; }
    }

    function switchTab(tab) {
      document.querySelectorAll('.tab-btn').forEach((b, i) => {
        b.classList.toggle('active', (tab === 'runner' && i === 0) || (tab === 'inspector' && i === 1));
      });
      document.getElementById('runner-view').style.display = tab === 'runner' ? 'flex' : 'none';
      document.getElementById('inspector-view').style.display = tab === 'inspector' ? 'flex' : 'none';
      if (tab === 'inspector') loadInspection();
    }

    async function loadFilesList() {
      const res = await fetch('/api/files');
      const files = await res.json();
      const sel = document.getElementById('file-select');
      sel.innerHTML = files.map(f => `<option value="${f.path}">${f.path} (${f.size_kb} KB)</option>`).join('');
    }

    async function loadInspection() {
      const file = document.getElementById('file-select').value;
      if (!file) return;
      const q = document.getElementById('inspect-query').value;
      const multi = document.getElementById('only-multi').checked ? '1' : '0';
      const res = await fetch(`/api/inspect?file=${encodeURIComponent(file)}&q=${encodeURIComponent(q)}&multi=${multi}`);
      const data = await res.json();
      document.getElementById('inspect-stats').textContent = `Exibindo ${data.items.length} de ${data.filtered} (total: ${data.total})`;
      document.getElementById('json-output').textContent = JSON.stringify(data.items, null, 2);
    }

    init();
  </script>
</body>
</html>
"""


class ScraperIDEHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            raw = HTML_PAGE.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if parsed.path == "/api/presets":
            self._send_json(PRESETS)
            return

        if parsed.path == "/api/status":
            qs = urllib.parse.parse_qs(parsed.query)
            offset = int(qs.get("offset", ["0"])[0])
            self._send_json(MANAGER.snapshot(offset=offset))
            return

        if parsed.path == "/api/files":
            self._send_json(list_json_files())
            return

        if parsed.path == "/api/inspect":
            qs = urllib.parse.parse_qs(parsed.query)
            rel_file = qs.get("file", [""])[0]
            q = qs.get("q", [""])[0]
            only_multi = qs.get("multi", ["0"])[0] == "1"
            try:
                self._send_json(inspect_json_file(rel_file, query=q, only_multi=only_multi))
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=400)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/preview":
            try:
                cmd = build_command_from_payload(self._read_body())
                self._send_json({"command": " ".join(cmd)})
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=400)
            return

        if parsed.path == "/api/run":
            try:
                cmd = build_command_from_payload(self._read_body())
                ok, msg = MANAGER.start(cmd)
                self._send_json({"ok": ok, "message": msg}, status=200 if ok else 409)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=400)
            return

        if parsed.path == "/api/stop":
            ok, msg = MANAGER.stop()
            self._send_json({"ok": ok, "message": msg})
            return

        self.send_error(HTTPStatus.NOT_FOUND)


def start_ide(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    server = ThreadingHTTPServer((host, port), ScraperIDEHandler)
    url = f"http://{host}:{port}"
    print(f"🚀 UnBook Scraper IDE rodando em {url}")
    print(f"🐍 Python: {PYTHON_BIN}")
    print("Pressione Ctrl+C para encerrar.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando Scraper IDE...")
        server.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="UnBook Scraper Web IDE")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    start_ide(host=args.host, port=args.port, open_browser=not args.no_browser)
