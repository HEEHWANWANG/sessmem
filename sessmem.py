#!/usr/bin/python3
"""sessmem: per-project session journal and compaction handoff for Claude Code.

Hooks (a project's .claude/settings.json only):
  SessionStart     -> catch up unsummarised past sessions (background); inject fixed rules, this session's
                      handoff (after compact/resume) and the recent journal
  PreCompact       -> write a structured handoff of the session so far, then a journal summary (background)
  UserPromptSubmit -> deliver a handoff that was not ready yet when the compacted session restarted
  SessionEnd       -> journal summary of the rest of the session (background)
Summaries are made with `claude -p --model haiku` (the user's Anthropic plan), run from /tmp with
--no-session-persistence so no hooks fire and nothing is saved.
Store: ~/.claude/sessmem/projects/<project path, non-alnum -> '-'>/ or, when the session was started with
SESSMEM_TRACK=<name>, ~/.claude/sessmem/tracks/<name>/. A session keeps the store it first used (resume, compact).
Standard library only; runs with /usr/bin/python3 (3.6).
"""
import json, os, re, shutil, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
CLAUDE = os.environ.get('SESSMEM_CLAUDE') or shutil.which('claude') or os.path.expanduser('~/.local/bin/claude')
MODEL = os.environ.get('SESSMEM_MODEL', 'haiku')
INJECT_N, INJECT_CHARS = 8, 8000           # journal injected at session start
IDLE_MIN = float(os.environ.get('SESSMEM_IDLE_MIN', 15))   # a past transcript idle this long counts as ended
MAX_IN = 80000                             # chars of transcript text for a journal summary
MAX_HANDOFF_IN = 150000                    # chars of transcript text for a handoff
PENDING_MAX = 1800                         # give up delivering a late handoff after this many seconds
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

HANDOFF_PROMPT = """다음은 곧 압축(요약)될 Claude Code 세션의 기록이다(사용자 메시지, 어시스턴트 답, 도구 호출 요약).
압축 뒤 같은 세션을 이어갈 어시스턴트에게 줄 인계 메모를 한국어로 써라. 일반 요약이 아니라, 압축 요약에서 빠지기 쉬운
구체적 상태를 정확히 남기는 것이 목적이다. 아래 제목과 순서를 그대로 쓰고, 각 항목은 불릿으로, 전체 60줄 이내.

## 사용자가 이 세션에서 정한 규칙·선호
(말투·언어, 승인 없이 하지 말 것, 보고 방식 등. 사용자가 여러 번 고쳐 준 것은 '반복 지적'이라고 표시)
## 내린 결정
(무엇을 어떻게 하기로 했는지, 사용자가 고른 선택지)
## 진행 중인 작업
(실행 중인 잡·프로세스의 ID·노드·예상 완료, 백그라운드 에이전트·도구의 역할, 기다리는 산출물)
## 핵심 경로와 파일
(정본 파일, 출력 위치, 임시 파일 위치와 그것이 노드 이동 등으로 사라질 수 있는지)
## 핵심 수치·결과
(이후 대화에서 다시 인용될 숫자, 판정)
## 사용자에게 묻고 기다리는 것
## 다음 할 일

규칙: 기록에 있는 것만 쓴다. 참가자 ID, 토큰·비밀번호 같은 비밀값은 쓰지 않는다. 경로·ID·숫자는 기록 그대로 옮긴다.
해당 내용이 없는 제목은 '- 없음'. 메모 외의 말은 쓰지 않는다.

=== 세션 기록 ===
"""


def now_et():
    os.environ['TZ'] = 'America/New_York'; time.tzset()
    return time.strftime('%Y-%m-%d %H:%M %Z')


def slug(s):
    return re.sub(r'[^A-Za-z0-9]', '-', s)


def ensure(d):
    for sub in ('summaries', 'state', 'logs', 'handoff'):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    return d


def since():
    """sessions last active before sessmem was first used are never summarised"""
    p = os.path.join(HERE, 'installed_at')
    if not os.path.exists(p):
        os.makedirs(HERE, exist_ok=True); open(p, 'w').write(str(time.time()))
    return float(open(p).read())


def default_store(project):
    track = re.sub(r'[^A-Za-z0-9_.-]', '', os.environ.get('SESSMEM_TRACK', ''))
    if track:
        return os.path.join(HERE, 'tracks', track)
    return os.path.join(HERE, 'projects', slug(os.path.abspath(project)))


def mapped_store(sid):
    p = os.path.join(HERE, 'sessions', sid)
    return open(p).read().strip() if sid and os.path.exists(p) else None


def store_for(sid, project):
    """a session keeps the store it first used; returns (store dir, newly mapped?)"""
    st = mapped_store(sid)
    if st:
        return ensure(st), False
    st = ensure(default_store(project))
    if sid:
        os.makedirs(os.path.join(HERE, 'sessions'), exist_ok=True)
        open(os.path.join(HERE, 'sessions', sid), 'w').write(st)
    return st, True


def log(st, msg):
    with open(os.path.join(st, 'logs', 'sessmem.log'), 'a') as f:
        f.write('%s %s\n' % (now_et(), msg))


def redact(s):
    for rx, rep in REDACT:
        s = rx.sub(rep, s)
    return s


def extract(path, start, limit=MAX_IN):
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
    if len(text) > limit:
        head = limit // 8
        text = text[:head] + '\n...(중략)...\n' + text[-(limit - head):]
    return text, n, useful


def lock(st, name):
    p = os.path.join(st, 'state', name + '.lock')
    try:
        if os.path.exists(p) and time.time() - os.path.getmtime(p) > LOCK_STALE:
            os.remove(p)
        os.close(os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return p
    except OSError:
        return None


def ask(prompt):
    env = {k: v for k, v in os.environ.items() if not k.startswith('CLAUDE_PROJECT')}
    env['SESSMEM_CHILD'] = '1'
    r = subprocess.run([CLAUDE, '-p', '--model', MODEL, '--no-session-persistence', '--output-format', 'text'],
                       input=prompt, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True, cwd='/tmp', env=env, timeout=600)
    return r.returncode, redact(r.stdout.strip()), r.stderr.strip()[-300:]


def write(path, text):
    open(path + '.tmp', 'w').write(text); os.replace(path + '.tmp', path)


def summarize(transcript, st, why):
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
        rc, summ, err = ask(PROMPT + text)
        if rc != 0 or not summ:
            log(st, 'fail %s (%s): rc=%s %s' % (sid[:8], why, rc, err)); return
        s['parts'] += 1
        fn = os.path.join(st, 'summaries', '%s__%s__p%d.md' % (time.strftime('%Y%m%d-%H%M'), sid[:8], s['parts']))
        write(fn, '### %s · 세션 %s (부분 %d, %s)\n%s\n' % (now_et(), sid[:8], s['parts'], why, summ))
        s['done_upto'] = n
        write(sp, json.dumps(s))
        log(st, 'ok %s (%s): lines %d, part %d' % (sid[:8], why, n, s['parts']))
    except Exception as e:  # never break the user's session
        log(st, 'error %s (%s): %r' % (sid[:8], why, e))
    finally:
        try: os.remove(lk)
        except OSError: pass


def handoff(transcript, st):
    sid = os.path.basename(transcript)[:-6]
    lk = lock(st, sid + '.handoff')
    if not lk:
        log(st, 'skip handoff %s: locked' % sid[:8]); return
    try:
        text, n, useful = extract(transcript, 0, MAX_HANDOFF_IN)
        if useful < 2:
            log(st, 'skip handoff %s: nothing' % sid[:8]); return
        rc, memo, err = ask(HANDOFF_PROMPT + text)
        if rc != 0 or not memo:
            log(st, 'fail handoff %s: rc=%s %s' % (sid[:8], rc, err)); return
        write(os.path.join(st, 'handoff', sid + '.md'), '# 인계 메모 (%s, 압축 직전 기준)\n\n%s\n' % (now_et(), memo))
        log(st, 'ok handoff %s: lines %d' % (sid[:8], n))
    except Exception as e:
        log(st, 'error handoff %s: %r' % (sid[:8], e))
    finally:
        try: os.remove(lk)
        except OSError: pass


def spawn(args):
    subprocess.Popen([sys.executable, os.path.abspath(__file__)] + args, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


def pending(st, tdir, current):
    """past sessions in this transcript folder that belong to this store and still have unsummarised lines"""
    t0, out = since(), []
    for fn in os.listdir(tdir):
        sid = fn[:-6]
        if not fn.endswith('.jsonl') or sid == current:
            continue
        p = os.path.join(tdir, fn); m = os.path.getmtime(p)
        if m < t0 or time.time() - m < IDLE_MIN * 60:
            continue
        owner = mapped_store(sid)
        if owner is None and os.path.basename(os.path.dirname(st)) != 'projects':
            continue                       # an unlabelled session never goes to a track store
        if (owner or st) != st:
            continue                       # belongs to another track or project
        sp = os.path.join(st, 'state', sid + '.json')
        done = json.load(open(sp))['done_upto'] if os.path.exists(sp) else 0
        if sum(1 for _ in open(p)) > done:
            out.append(p)
    return sorted(out, key=os.path.getmtime)


def journal(st):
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


def rules(st):
    p = os.path.join(st, 'rules.md')
    t = open(p).read().strip() if os.path.exists(p) else ''
    return ('## 이 프로젝트의 고정 규칙 (sessmem rules.md)\n' + t) if t else None


def handoff_text(st, sid, after=0.0):
    p = os.path.join(st, 'handoff', sid + '.md')
    if sid and os.path.exists(p) and os.path.getmtime(p) >= after:
        return ('## 이 세션의 인계 메모 (sessmem, 압축 직전에 만듦)\n'
                '압축으로 흐려졌을 수 있는 규칙·결정·진행 중 작업·경로다. 압축 요약과 다르면 이 메모와 실제 파일을 확인하라.\n\n'
                + open(p).read().strip())
    return None


def emit(event, parts):
    parts = [p for p in parts if p]
    if parts:
        print(json.dumps({'hookSpecificOutput': {'hookEventName': event, 'additionalContext': '\n\n'.join(parts)}},
                         ensure_ascii=False))


def hook(event):
    if os.environ.get('SESSMEM_CHILD'):
        return
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = {}
    project = os.environ.get('CLAUDE_PROJECT_DIR') or data.get('cwd') or os.getcwd()
    tp, sid = data.get('transcript_path', ''), data.get('session_id', '')
    since()
    st, new = store_for(sid, project)
    flag = os.path.join(st, 'state', sid + '.handoff_pending')
    cat = os.path.join(st, 'state', sid + '.compact_at')
    if event == 'SessionStart':
        source = data.get('source', 'startup')
        if new:
            log(st, 'session %s mapped (%s)' % (sid[:8], source))
        if tp and os.path.isdir(os.path.dirname(tp)):
            todo = pending(st, os.path.dirname(tp), sid)
            if todo:
                log(st, 'catch-up %d session(s)' % len(todo))
                spawn(['catchup', st] + todo)
        ho = None
        if source == 'compact':
            after = float(open(cat).read()) if os.path.exists(cat) else 0.0
            ho = handoff_text(st, sid, after)
            if ho is None and os.path.exists(cat):
                write(flag, str(time.time()))      # deliver with the next prompt once it is written
                log(st, 'handoff %s not ready at restart; pending' % sid[:8])
        elif source == 'resume':
            ho = handoff_text(st, sid)
        emit('SessionStart', [rules(st), ho, journal(st)])
    elif event == 'UserPromptSubmit':
        if os.path.exists(flag):
            if time.time() - float(open(flag).read()) > PENDING_MAX:
                os.remove(flag); log(st, 'handoff %s pending expired' % sid[:8]); return
            ho = handoff_text(st, sid, float(open(cat).read()) if os.path.exists(cat) else 0.0)
            if ho:
                os.remove(flag); log(st, 'handoff %s delivered late' % sid[:8])
                emit('UserPromptSubmit', [rules(st), ho])
    elif event == 'PreCompact' and tp and os.path.exists(tp):
        write(cat, str(time.time()))
        spawn(['precompact', tp, st])
    elif event == 'SessionEnd' and tp and os.path.exists(tp):
        spawn(['summarize', tp, st, event])


def main():
    a = sys.argv[1:]
    if a[:1] == ['hook']:
        hook(a[1])
    elif a[:1] == ['summarize']:
        summarize(a[1], ensure(a[2]), a[3])
    elif a[:1] == ['precompact']:
        st = ensure(a[2])
        handoff(a[1], st)
        summarize(a[1], st, 'PreCompact')
    elif a[:1] == ['catchup']:
        for t in a[2:]:
            summarize(t, ensure(a[1]), 'catch-up')


if __name__ == '__main__':
    main()
