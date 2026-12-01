#!/usr/bin/python3
"""sessmem: per-project session journal for Claude Code (custom replacement for claude-mem, 2026-12-01).

Hooks (project .claude/settings.json only):
  SessionStart -> catch up unsummarised past sessions in the background + inject recent summaries
  PreCompact   -> summarise the current session so far (background)
  SessionEnd   -> summarise the rest of the session (background)
Summaries are made with `claude -p --model haiku` (the user's Anthropic plan), run from /tmp with
--no-session-persistence so no hooks fire and nothing is saved. Store: ~/.claude/sessmem/projects/<project path with non-alnum -> '-'>/.
Standard library only; runs with /usr/bin/python3 (3.6).
"""
import json, os, re, shutil, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
CLAUDE = os.environ.get('SESSMEM_CLAUDE') or shutil.which('claude') or os.path.expanduser('~/.local/bin/claude')
MODEL = os.environ.get('SESSMEM_MODEL', 'haiku')
INJECT_N, INJECT_CHARS = 8, 8000          # how much to inject at session start
IDLE_MIN = float(os.environ.get('SESSMEM_IDLE_MIN', 15))                              # a past transcript idle this long is treated as ended
MAX_IN = 80000                             # chars of transcript text sent to the summariser
LOCK_STALE = 1800

REDACT = [(re.compile(p), r) for p, r in [
    (r'\bsub-[A-Za-z0-9]+', '[ID]'), (r'\bNDAR[A-Z0-9]{6,}', '[ID]'), (r'\b\d{3}_S_\d{4}\b', '[ID]'),
    (r'eyJ[A-Za-z0-9_\-]{20,}', '[SECRET]'), (r'\bghp_[A-Za-z0-9]{20,}', '[SECRET]'),
    (r'\bgithub_pat_[A-Za-z0-9_]{20,}', '[SECRET]'), (r'\bA[KS]IA[0-9A-Z]{16}\b', '[SECRET]'),
    (r'(?i)(api[_-]?key|token|password|secret)(\s*[=:]\s*)\S+', r'\1\2[SECRET]')]]

PROMPT = """다음은 Claude Code 세션 기록의 일부다(사용자 메시지, 어시스턴트 답, 도구 호출 요약).
다음 세션이 이어서 일할 수 있도록 한국어로 요약하라. 형식: 불릿 최대 12줄, 아래 순서.
- 한 일과 결과(핵심 수치·판정 포함)
- 사용자의 지시·결정·선호(그대로의 뜻으로)
- 만들거나 바꾼 파일·경로, 실행 중인 잡(잡 ID·노드)
- 남은 일과 다음 단계
규칙: 참가자 ID, 토큰·비밀번호 같은 비밀값은 쓰지 않는다. 기록에 없는 내용을 지어내지 않는다.
기록에 실질적인 작업이 없으면 '- (기록할 작업 없음)' 한 줄만 쓴다. 요약 외의 말은 쓰지 않는다.

=== 세션 기록 ===
"""


def now_et():
    os.environ['TZ'] = 'America/New_York'; time.tzset()
    return time.strftime('%Y-%m-%d %H:%M %Z')


def store(project):
    d = os.path.join(HERE, 'projects', re.sub(r'[^A-Za-z0-9]', '-', os.path.abspath(project)))
    for sub in ('summaries', 'state', 'logs'):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    marker = os.path.join(d, 'state', 'installed_at')
    if not os.path.exists(marker):
        open(marker, 'w').write(str(time.time()))
    return d


def log(st, msg):
    with open(os.path.join(st, 'logs', 'sessmem.log'), 'a') as f:
        f.write('%s %s\n' % (now_et(), msg))


def redact(s):
    for rx, rep in REDACT:
        s = rx.sub(rep, s)
    return s


def extract(path, start):
    """conversational lines from index `start`; returns (text, n_lines_total, n_useful)"""
    out, useful, n = [], 0, 0
    with open(path) as f:
        for i, line in enumerate(f):
            n = i + 1
            if i < start:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            t = o.get('type')
            if (t not in ('user', 'assistant') or o.get('isMeta') or o.get('isSidechain')
                    or o.get('isCompactSummary') or o.get('isVisibleInTranscriptOnly')):
                continue
            c = (o.get('message') or {}).get('content')
            blocks = [{'type': 'text', 'text': c}] if isinstance(c, str) else (c or [])
            for b in blocks:
                bt = b.get('type')
                if bt == 'text' and b.get('text', '').strip():
                    txt = re.sub(r'<system-reminder>.*?</system-reminder>', '', b['text'], flags=re.S).strip()
                    if txt.startswith(('<local-command', '<command-name>', '<command-message>')):
                        txt = ''
                    if txt:
                        out.append(('[사용자] ' if t == 'user' else '[어시스턴트] ') + txt[:2000 if t == 'user' else 1500])
                        useful += 1
                elif bt == 'tool_use':
                    inp = b.get('input') or {}
                    key = inp.get('command') or inp.get('file_path') or inp.get('pattern') or inp.get('description') or inp.get('prompt') or ''
                    out.append('[도구 %s] %s' % (b.get('name'), str(key)[:200]))
                    useful += 1
                elif bt == 'tool_result' and b.get('is_error'):
                    out.append('[도구 오류] %s' % str(b.get('content'))[:200])
    text = redact('\n'.join(out))
    if len(text) > MAX_IN:
        text = text[:10000] + '\n...(중략)...\n' + text[-(MAX_IN - 10000):]
    return text, n, useful


def lock(st, sid):
    p = os.path.join(st, 'state', sid + '.lock')
    try:
        if os.path.exists(p) and time.time() - os.path.getmtime(p) > LOCK_STALE:
            os.remove(p)
        os.close(os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return p
    except OSError:
        return None


def summarize(transcript, project, why):
    st = store(project)
    sid = os.path.basename(transcript)[:-6]
    lk = lock(st, sid)
    if not lk:
        log(st, 'skip %s (%s): locked' % (sid[:8], why)); return
    try:
        sp = os.path.join(st, 'state', sid + '.json')
        s = json.load(open(sp)) if os.path.exists(sp) else {'done_upto': 0, 'parts': 0}
        text, n, useful = extract(transcript, s['done_upto'])
        if useful < 2:
            log(st, 'skip %s (%s): nothing new' % (sid[:8], why)); return
        env = {k: v for k, v in os.environ.items() if not k.startswith('CLAUDE_PROJECT')}
        env['SESSMEM_CHILD'] = '1'
        r = subprocess.run([CLAUDE, '-p', '--model', MODEL, '--no-session-persistence', '--output-format', 'text'],
                           input=PROMPT + text, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, cwd='/tmp', env=env, timeout=600)
        summ = redact(r.stdout.strip())
        if r.returncode != 0 or not summ:
            log(st, 'fail %s (%s): rc=%s %s' % (sid[:8], why, r.returncode, r.stderr.strip()[-300:])); return
        s['parts'] += 1
        stamp = now_et()
        fn = os.path.join(st, 'summaries', '%s__%s__p%d.md' % (time.strftime('%Y%m%d-%H%M'), sid[:8], s['parts']))
        body = '### %s · 세션 %s (부분 %d, %s)\n%s\n' % (stamp, sid[:8], s['parts'], why, summ)
        open(fn + '.tmp', 'w').write(body); os.replace(fn + '.tmp', fn)
        s['done_upto'] = n
        open(sp + '.tmp', 'w').write(json.dumps(s)); os.replace(sp + '.tmp', sp)
        log(st, 'ok %s (%s): lines %d, part %d' % (sid[:8], why, n, s['parts']))
    except Exception as e:  # never break the user's session
        log(st, 'error %s (%s): %r' % (sid[:8], why, e))
    finally:
        try: os.remove(lk)
        except OSError: pass


def spawn(args):
    subprocess.Popen([sys.executable, os.path.abspath(__file__)] + args, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


def pending(st, tdir, current):
    since = float(open(os.path.join(st, 'state', 'installed_at')).read())
    out = []
    for fn in os.listdir(tdir):
        if not fn.endswith('.jsonl') or fn[:-6] == current:
            continue
        p = os.path.join(tdir, fn); m = os.path.getmtime(p)
        if m < since or time.time() - m < IDLE_MIN * 60:
            continue
        sp = os.path.join(st, 'state', fn[:-6] + '.json')
        done = json.load(open(sp))['done_upto'] if os.path.exists(sp) else 0
        if sum(1 for _ in open(p)) > done:
            out.append(p)
    return sorted(out, key=os.path.getmtime)


def inject(st):
    d = os.path.join(st, 'summaries')
    files = sorted((f for f in os.listdir(d) if f.endswith('.md')), reverse=True)[:INJECT_N]
    parts, total = [], 0
    for f in files:
        t = open(os.path.join(d, f)).read().strip()
        if '(기록할 작업 없음)' in t:
            continue
        if total + len(t) > INJECT_CHARS:
            break
        parts.append(t); total += len(t)
    if not parts:
        return None
    return ('## 최근 세션 일지 (sessmem 자동 요약, 최신순)\n'
            '지난 세션들의 자동 요약이다. 참고용이며, 사용자 지시·메모리·실제 파일이 우선한다.\n\n' + '\n\n'.join(parts))


def hook(event):
    if os.environ.get('SESSMEM_CHILD'):
        return
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = {}
    project = os.environ.get('CLAUDE_PROJECT_DIR') or data.get('cwd') or os.getcwd()
    tp, sid = data.get('transcript_path', ''), data.get('session_id', '')
    st = store(project)
    if event == 'SessionStart':
        if tp and os.path.isdir(os.path.dirname(tp)):
            todo = pending(st, os.path.dirname(tp), sid)
            if todo:
                log(st, 'catch-up %d session(s)' % len(todo))
                spawn(['catchup', project] + todo)
        ctx = inject(st)
        if ctx:
            print(json.dumps({'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': ctx}},
                             ensure_ascii=False))
    elif event in ('PreCompact', 'SessionEnd') and tp and os.path.exists(tp):
        spawn(['summarize', tp, project, event])


def main():
    a = sys.argv[1:]
    if a[:1] == ['hook']:
        hook(a[1])
    elif a[:1] == ['summarize']:
        summarize(a[1], a[2], a[3])
    elif a[:1] == ['catchup']:
        for t in a[2:]:
            summarize(t, a[1], 'catch-up')


if __name__ == '__main__':
    main()
