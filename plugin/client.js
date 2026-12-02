window.__ModuleLoader__.load({
  id: '@local/dsh-omnivision',
  factory(require) {
    const React = require('react')
    const h = React.createElement
    const { useEffect, useRef, useState } = React

    const PROFILES = [
      { id: 'energy', label: '省电', hint: '5s / 文字关 / 1 线程' },
      { id: 'standard', label: '标准', hint: '2s / 文字开 / 4 线程' },
      { id: 'performance', label: '性能', hint: '1s / 文字开 / 全核（云端识图需在设置开启 allowCloud）' },
    ]
    const VALID_PROFILES = ['energy', 'standard', 'performance']

    const MODES = [
      { id: 'passive', label: '待机', hint: '停止后台循环并释放按键' },
      { id: 'watch', label: '陪追剧', hint: '2x2宫格 + WASAPI音频 + [SILENT]低打扰' },
      { id: 'game_turn', label: '慢代打', hint: '回合/卡牌/Galgame 原生直看' },
      { id: 'game_action', label: '动作代打', hint: '快慢双系统 + 硬件扫描码驱动' },
    ]

    const OVERLAY_ROOT_ID = 'omnivision-overlay-root'
    const PORT_KEY = 'omnivision.sidecarPort'

    function isSilentText(text) {
      const s = String(text || '').trim()
      return !s || /^\[\s*SILENT\s*\]$/i.test(s)
    }

    function isSystemOrMetaText(text) {
      const s = String(text || '').trim()
      if (!s) return true
      if (/^(\[伴侣\/|\[余光\]|\[用户语音插话\]|视觉层就绪方式：|伴侣模式：|已入队播报|已静默跳过|TTS：|按住说话\(PTT\)|OmniVision|⏸ 已手动暂停|▶ 已恢复|✅ 已将)/i.test(s)) {
        return true
      }
      if (s.startsWith('{') && s.endsWith('}') && s.includes('"ok"')) return true
      return false
    }

    function cleanDanmakuText(text) {
      const s = String(text || '').trim()
      if (isSilentText(s) || isSystemOrMetaText(s)) return ''
      return s
        .replace(/```[\s\S]*?```/g, ' ')
        .replace(/`([^`]+)`/g, '$1')
        .replace(/https?:\/\/\S+/g, ' ')
        .replace(/[*_~#>]+/g, ' ')
        .replace(/\s+/g, ' ')
        .trim()
        .slice(0, 120)
    }

    function unwrapMessageObj(item) {
      if (!item || typeof item !== 'object') return null
      if (item.message && typeof item.message === 'object') return item.message
      if (item.data && typeof item.data === 'object' && (item.data.role || item.data.content)) return item.data
      return item
    }

    function extractMessageText(msg) {
      if (!msg) return ''
      if (typeof msg === 'string') return msg
      if (typeof msg.text === 'string') return msg.text
      if (typeof msg.content === 'string') return msg.content
      if (Array.isArray(msg.content)) {
        return msg.content
          .filter((b) => b && (b.type === 'text' || b.type === 'output_text' || typeof b.text === 'string'))
          .map((b) => String(b.text || ''))
          .join(' ')
      }
      if (Array.isArray(msg.parts)) {
        return msg.parts
          .filter((b) => b && typeof b.text === 'string')
          .map((b) => String(b.text || ''))
          .join(' ')
      }
      return ''
    }

    function unwrapSnap(obj) {
      if (!obj) return null
      try {
        if (typeof obj.getSnapshot === 'function') return obj.getSnapshot()
        if (typeof obj.getState === 'function') return obj.getState()
        if (obj.value !== undefined && typeof obj.value === 'object') return obj.value
        if (obj.state !== undefined && typeof obj.state === 'object') return obj.state
      } catch {}
      return obj
    }

    function latestAssistantFromStore(ctx, sid, debugOnceRef) {
      try {
        const stores = {
          sessions: ctx.get && ctx.get('sessions'),
          conversations: ctx.get && ctx.get('conversations'),
          conversation: ctx.get && ctx.get('conversation'),
          messages: ctx.get && ctx.get('messages'),
        }
        if (debugOnceRef && !debugOnceRef.current) {
          debugOnceRef.current = true
          try {
            const info = {}
            for (const [k, st] of Object.entries(stores)) {
              if (!st) continue
              const snap = unwrapSnap(st)
              const listSnap = st.list ? unwrapSnap(st.list) : null
              info[k] = {
                ownKeys: Object.keys(st).slice(0, 20),
                snapKeys: snap && typeof snap === 'object' ? Object.keys(snap).slice(0, 20) : typeof snap,
                listSnapKeys: listSnap && typeof listSnap === 'object' ? Object.keys(listSnap).slice(0, 20) : null,
              }
            }
            const mainEl = document.querySelector('main') || document.body
            const dataAttrs = new Set()
            Array.from(mainEl.querySelectorAll('*')).slice(0, 250).forEach((el) => {
              for (const attr of Array.from(el.attributes || [])) {
                if (attr.name.startsWith('data-')) dataAttrs.add(`${attr.name}=${attr.value.slice(0, 24)}`)
              }
            })
            console.info('[OmniVision] client store & DOM diagnostics (one-time):', {
              stores: info,
              sampleDataAttrs: Array.from(dataAttrs).slice(0, 25),
            })
          } catch {}
        }

        for (const st of Object.values(stores)) {
          if (!st) continue
          const snap = unwrapSnap(st)
          const listSnap = st.list ? unwrapSnap(st.list) : null
          const candidates = [snap, listSnap].filter(Boolean)
          for (const s of candidates) {
            const byId = s.byId || s.sessions || s.conversations || s.entities || {}
            const cur = (sid && byId[sid]) || unwrapSnap(s.current) || unwrapSnap(s.active) || null
            const rawMsgs =
              unwrapSnap(cur && (cur.messages || cur.entries || cur.items || cur.turns || cur.records)) ||
              unwrapSnap(s.messages || s.entries || s.items) ||
              null
            const msgs = Array.isArray(rawMsgs)
              ? rawMsgs
              : rawMsgs && typeof rawMsgs === 'object' && Array.isArray(rawMsgs.items)
                ? rawMsgs.items
                : null
            if (Array.isArray(msgs) && msgs.length) {
              for (let i = msgs.length - 1; i >= 0; i--) {
                const rawItem = msgs[i]
                const m = unwrapMessageObj(rawItem)
                if (!m) continue
                const role = String(m.role || m.author || m.sender || m.kind || '').toLowerCase()
                if (role === 'assistant' || role === 'model' || role === 'ai') {
                  const streaming = Boolean(m.streaming || m.pending || m.isStreaming || m.status === 'streaming')
                  if (streaming) return null
                  const text = extractMessageText(m)
                  if (!text) continue
                  const id = String(rawItem?.id || m.id || m.messageId || m.ts || m.createdAt || text.slice(0, 32))
                  return { id, text }
                }
              }
            }
          }
        }
      } catch {}
      return null
    }

    function latestAssistantFromDom() {
      try {
        const selectors = [
          '[data-role="assistant"]',
          '[data-message-role="assistant"]',
          '[data-author="assistant"]',
          '[data-sender="assistant"]',
          '[data-testid*="assistant"]',
          '[class*="assistant-message"]',
          '[class*="AssistantMessage"]',
          '[class*="message-assistant"]',
          '[class*="assistant"]',
          'main .markdown-body',
          'main [class*="markdown"]',
          'main .prose',
          'main article',
        ]
        for (const sel of selectors) {
          const nodes = Array.from(document.querySelectorAll(sel)).filter((el) => {
            if (!el || el.closest('#' + OVERLAY_ROOT_ID)) return false
            if (el.closest('nav, aside, header, footer, form')) return false
            const txt = String(el.innerText || '').trim()
            return txt.length >= 2 && !isSystemOrMetaText(txt)
          })
          if (nodes.length) {
            const last = nodes[nodes.length - 1]
            const text = String(last.innerText || '').trim()
            if (text) return { selector: sel, text }
          }
        }
      } catch {}
      return null
    }

    function parseLiveStateFromText(text) {
      const s = String(text || '')
      const out = {}
      const mApplied = s.match(/实际生效\s+(energy|standard|performance)/i)
      const mCfg = s.match(/档位[：:]\s*(?:配置\s+)?(energy|standard|performance)/i)
      if (mApplied) out.profile = mApplied[1].toLowerCase()
      else if (mCfg) out.profile = mCfg[1].toLowerCase()
      const mMode = s.match(/(?:伴侣底座[：:]\s*模式|伴侣模式[：:])\s*(passive|watch|game_turn|game_action)/i)
      if (mMode) out.mode = mMode[1].toLowerCase()
      const mTts = s.match(/TTS[：:]\s*(开|关)/)
      if (mTts) out.ttsOn = mTts[1] === '开'
      if (s.includes('已自动开启 TTS')) out.ttsOn = true
      const mPtt = s.match(/PTT\)[：:]\s*(开|已开启|关|已关闭)/)
      if (mPtt) out.pttOn = mPtt[1] === '开' || mPtt[1] === '已开启'
      if (s.includes('已手动暂停自动推帧')) out.pushPaused = true
      if (s.includes('已恢复自动推帧')) out.pushPaused = false
      const mPort = s.match(/Sidecar\s+127\.0\.0\.1:(\d{2,5})/i)
      if (mPort) out.sidecarPort = Number(mPort[1])
      return out
    }

    function currentSessionId(ctx) {
      try {
        const sessions = ctx.get && ctx.get('sessions')
        const list = sessions && sessions.list
        const snap = (list && list.getSnapshot && list.getSnapshot()) || (sessions && sessions.getSnapshot && sessions.getSnapshot())
        if (!snap) return null
        if (typeof snap.current === 'string') return snap.current
        if (snap.current && typeof snap.current.id === 'string') return snap.current.id
        if (typeof snap.currentId === 'string') return snap.currentId
        const byId = snap.byId || {}
        const order = Array.isArray(snap.order) ? snap.order : Object.keys(byId)
        return order.length ? order[order.length - 1] : null
      } catch {
        return null
      }
    }

    function DanmakuLayer({ items, fontSize, opacity }) {
      if (!items || !items.length) return null
      return h('div', {
        style: {
          position: 'fixed',
          left: '50%',
          bottom: 74,
          transform: 'translateX(-50%)',
          zIndex: 9990,
          pointerEvents: 'none',
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          gap: 6,
          maxWidth: '74vw',
        },
      }, items.map((it) => h('div', {
        key: it.id,
        style: {
          padding: '7px 16px',
          borderRadius: 999,
          background: 'var(--dsw-alias-bg-elevated, rgba(14, 18, 28, 0.85))',
          color: 'var(--dsw-alias-text-primary, #f5f8ff)',
          border: '1px solid var(--dsw-alias-border-subtle, rgba(130, 180, 255, 0.42))',
          boxShadow: '0 4px 16px rgba(0,0,0,0.42)',
          font: `${fontSize}px/1.45 Segoe UI, system-ui, sans-serif`,
          backdropFilter: 'blur(6px)',
          textAlign: 'center',
        },
      }, it.text)))
    }

    function Panel(props) {
      const ctx = props.ctx
      const [open, setOpen] = useState(false)
      const [busy, setBusy] = useState('')
      const [last, setLast] = useState('')
      const [mode, setMode] = useState('passive')
      const [pushPaused, setPushPaused] = useState(false)
      const [winKw, setWinKw] = useState('')
      const [danmakuOn, setDanmakuOn] = useState(true)
      const [ttsOn, setTtsOn] = useState(false)
      const [pttOn, setPttOn] = useState(false)
      const [danmakuFont, setDanmakuFont] = useState(14)
      const [danmakus, setDanmakus] = useState([])
      const [sidecarPort, setSidecarPort] = useState(() => {
        try { return Number(sessionStorage.getItem(PORT_KEY)) || 0 } catch { return 0 }
      })
      const lastSeenMsgRef = useRef('')
      const poppedSetRef = useRef(new Set())
      const danmakuSeqRef = useRef(0)
      const storeDebugOnceRef = useRef(false)
      const domStableRef = useRef({ text: '', changedAt: 0, firedText: '' })
      const mutCandidateRef = useRef({ el: null, text: '', changedAt: 0, firedText: '' })
      const PROFILE_KEY = 'omnivision.profile'
      const [profile, setProfile] = useState('standard')

      function syncProfile(nextVal) {
        if (!VALID_PROFILES.includes(nextVal)) return
        setProfile(nextVal)
        try { localStorage.setItem(PROFILE_KEY, nextVal) } catch {}
      }

      function rememberPort(p) {
        if (!p || !Number.isFinite(p)) return
        setSidecarPort(p)
        try { sessionStorage.setItem(PORT_KEY, String(p)) } catch {}
      }

      function pushDanmaku(text, bypassMetaFilter = false) {
        if (!danmakuOn) return
        const clean = bypassMetaFilter
          ? (isSilentText(text) ? '' : String(text || '').trim().slice(0, 120))
          : cleanDanmakuText(text)
        if (!clean) return
        const sig = clean.slice(0, 64)
        if (!bypassMetaFilter && poppedSetRef.current.has(sig)) return
        if (!bypassMetaFilter) {
          poppedSetRef.current.add(sig)
          if (poppedSetRef.current.size > 80) {
            const first = poppedSetRef.current.values().next().value
            poppedSetRef.current.delete(first)
          }
        }
        const id = Date.now() + '-' + Math.random().toString(36).slice(2, 6)
        setDanmakus((prev) => [...prev.slice(-2), { id, text: clean }])
        setTimeout(() => {
          setDanmakus((prev) => prev.filter((x) => x.id !== id))
        }, 7000)
      }

      useEffect(() => {
        let alive = true
        async function pull() {
          try {
            const d = await ctx.remote?.settings?.describe?.()
            const list = Array.isArray(d?.namespaces) ? d.namespaces : []
            const ns = list.find((n) => {
              const id = String((n && (n.ns || n.id || n.name)) || '')
              return id === 'omnivision' || id === '@local/dsh-omnivision' || id.endsWith('/omnivision')
            })
            if (ns) {
              const raw = ns.value && ns.value.profile
              const resolved = VALID_PROFILES.includes(String(raw)) ? String(raw) : 'standard'
              if (alive) syncProfile(resolved)
              return
            }
          } catch {}
          if (alive) setProfile('standard')
        }
        void pull()
        let off
        try {
          off = ctx.remote?.$on?.('settings/document-updated', () => { void pull() })
        } catch {}
        return () => {
          alive = false
          try { off?.() } catch {}
        }
      }, [])

      // 注：v0.16.9 起 sidecar 全面启用 Bearer Token 鉴权并关闭 CORS 通配符，
      // 不再在浏览器渲染层直接无鉴权请求 127.0.0.1；真实回复弹幕由下方 DOM MutationObserver + Store 驱动，
      // 面板操作均走 DSH 宿主命令通道（ctx.remote.commands.execute）。

      // Layer 2 (MutationObserver + Selector DOM Scanner) + Layer 3 (Flexible Store Extractor)
      useEffect(() => {
        if (!danmakuOn && !ttsOn) return

        const initDom = latestAssistantFromDom()
        if (initDom?.text) {
          domStableRef.current = { text: initDom.text, changedAt: Date.now(), firedText: initDom.text }
          const cleanInit = cleanDanmakuText(initDom.text)
          if (cleanInit) poppedSetRef.current.add(cleanInit.slice(0, 64))
        }

        // General MutationObserver catches newly streaming text in <main> regardless of CSS class names
        let observer = null
        try {
          if (typeof MutationObserver === 'function' && document.body) {
            observer = new MutationObserver((mutations) => {
              for (const mut of mutations) {
                const rawTarget = mut.target
                const el = rawTarget && rawTarget.nodeType === 1 ? rawTarget : rawTarget && rawTarget.parentElement
                if (!el || !el.closest) continue
                if (el.closest('#' + OVERLAY_ROOT_ID)) continue
                if (el.closest('nav, aside, header, footer, form, textarea, input, button, [contenteditable="true"]')) continue
                const block =
                  el.closest('[data-role="assistant"], [data-message-role="assistant"], article, [class*="markdown"], .prose, p, div') || el
                if (!block || block.closest('#' + OVERLAY_ROOT_ID)) continue
                // Skip giant page-level wrappers
                const txt = String(block.innerText || '').trim()
                if (txt.length < 4 || txt.length > 2000) continue
                if (isSystemOrMetaText(txt)) continue
                // Skip explicit user bubble if clearly marked
                if (block.closest('[data-role="user"], [data-message-role="user"], [data-author="user"]')) continue
                mutCandidateRef.current = {
                  el: block,
                  text: txt,
                  changedAt: Date.now(),
                  firedText: mutCandidateRef.current.firedText,
                }
              }
            })
            observer.observe(document.querySelector('main') || document.body, {
              childList: true,
              subtree: true,
              characterData: true,
            })
          }
        } catch {}

        const emitText = (rawText) => {
          const clean = cleanDanmakuText(rawText)
          if (!clean) return false
          if (danmakuOn) pushDanmaku(clean)
          // 注：自动 TTS 由 host.js 经鉴权通道触发，渲染层不再直连 127.0.0.1
          return true
        }

        const checkNow = () => {
          const now = Date.now()
          const sid = currentSessionId(ctx)
          if (sid) {
            const latest = latestAssistantFromStore(ctx, sid, storeDebugOnceRef)
            if (latest && latest.id && latest.id !== lastSeenMsgRef.current) {
              const isFirstSeed = lastSeenMsgRef.current === ''
              lastSeenMsgRef.current = latest.id
              if (!isFirstSeed && emitText(latest.text)) return
            }
          }

          const domHit = latestAssistantFromDom()
          if (domHit && domHit.text) {
            const st = domStableRef.current
            if (domHit.text !== st.text) {
              st.text = domHit.text
              st.changedAt = now
            } else if (domHit.text !== st.firedText && now - st.changedAt >= 1100) {
              st.firedText = domHit.text
              if (emitText(domHit.text)) return
            }
          }

          const mc = mutCandidateRef.current
          if (mc.text && mc.text !== mc.firedText && now - mc.changedAt >= 1300) {
            mc.firedText = mc.text
            emitText(mc.text)
          }
        }

        const timer = setInterval(checkNow, 800)
        return () => {
          clearInterval(timer)
          try { observer?.disconnect() } catch {}
        }
      }, [danmakuOn, ttsOn, sidecarPort])

      async function run(cmd, label) {
        const sid = currentSessionId(ctx)
        if (!sid) {
          setLast('先在左侧打开一个会话，再点这里')
          return
        }
        setBusy(label)
        setLast('')
        try {
          const r = await ctx.remote?.commands?.execute(sid, cmd, [])
          const res = r && r.result
          const text = typeof r === 'string' ? r : (res && typeof res.text === 'string' ? res.text : (r && (r.text || r.message)) || '')
          const parsed = parseLiveStateFromText(text)
          if (parsed.profile) syncProfile(parsed.profile)
          if (parsed.mode) setMode(parsed.mode)
          if (typeof parsed.ttsOn === 'boolean') setTtsOn(parsed.ttsOn)
          if (typeof parsed.pttOn === 'boolean') setPttOn(parsed.pttOn)
          if (typeof parsed.pushPaused === 'boolean') setPushPaused(parsed.pushPaused)
          if (parsed.sidecarPort) rememberPort(parsed.sidecarPort)
          const summary = text ? String(text).split('\n').slice(0, 3).join(' · ') : '已执行'
          setLast(summary)
          if (label === 'mode' || label === 'stop') pushDanmaku(summary, true)
        } catch (e) {
          setLast('执行失败：' + String((e && e.message) || e))
        } finally {
          setBusy('')
        }
      }

      const pillStyle = {
        position: 'fixed', right: 20, bottom: 118, zIndex: 9995,
        display: 'flex', alignItems: 'center', gap: 8,
        padding: '6px 12px', borderRadius: 999,
        background: 'var(--dsw-alias-bg-elevated, rgba(20,22,30,.92))',
        color: 'var(--dsw-alias-text-primary, #e8eefc)',
        border: '1px solid var(--dsw-alias-border-subtle, rgba(255,255,255,.16))',
        boxShadow: '0 6px 20px rgba(0,0,0,.28)', cursor: 'pointer',
        font: '12px/1.4 Segoe UI, system-ui, sans-serif', userSelect: 'none',
      }
      const cardStyle = {
        position: 'fixed', right: 20, bottom: 158, zIndex: 9995, width: 318,
        background: 'var(--dsw-alias-bg-elevated, rgba(20,22,30,.96))',
        color: 'var(--dsw-alias-text-primary, #e8eefc)',
        border: '1px solid var(--dsw-alias-border-subtle, rgba(255,255,255,.16))',
        borderRadius: 12, padding: 12, boxShadow: '0 10px 30px rgba(0,0,0,.35)',
        font: '12px/1.5 Segoe UI, system-ui, sans-serif',
      }
      const row = { display: 'flex', gap: 6, marginBottom: 8 }
      const btn = (active, danger = false, warn = false) => ({
        flex: 1, padding: '6px 4px', borderRadius: 8, cursor: 'pointer',
        background: danger
          ? 'var(--dsw-alias-bg-danger, #c93434)'
          : warn
            ? 'var(--dsw-alias-bg-warning, #b87414)'
            : active
              ? 'var(--dsw-alias-bg-accent, #2f6feb)'
              : 'var(--dsw-alias-bg-subtle, rgba(255,255,255,.06))',
        color: 'var(--dsw-alias-text-primary, #f5f8ff)',
        border: danger ? '1px solid var(--dsw-alias-border-danger, rgba(255,140,140,.45))' : '1px solid var(--dsw-alias-border-subtle, rgba(255,255,255,.16))',
        font: '12px/1.4 Segoe UI, system-ui, sans-serif',
      })

      const dotColor = pushPaused ? 'var(--dsw-alias-text-warning, #b87414)' : mode === 'passive' ? 'var(--dsw-alias-text-success, #49c26b)' : mode === 'watch' ? 'var(--dsw-alias-text-accent, #4fa8ff)' : 'var(--dsw-alias-text-warning, #f5a623)'

      return h('div', { id: OVERLAY_ROOT_ID },
        danmakuOn && h(DanmakuLayer, { items: danmakus, fontSize: danmakuFont, opacity: 0.82 }),
        open && h('div', { style: cardStyle },
          h('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontWeight: 600, marginBottom: 8 } },
            h('span', null, 'OmniVision v0.17.12 伴侣底座'),
            h('span', { style: { fontSize: 11, opacity: .7 } }, (pushPaused ? '已暂停 · ' : '') + mode),
          ),
          h('div', { style: row }, MODES.map((m) => h('button', {
            key: m.id,
            style: btn(mode === m.id),
            title: m.hint,
            onClick: () => {
              setMode(m.id)
              if (m.id === 'passive') setPushPaused(false)
              const suffix = m.id !== 'passive' && winKw.trim() ? ' ' + winKw.trim() : ''
              void run('/omnivision mode ' + m.id + suffix, 'mode')
            },
          }, m.label))),
          h('div', { style: { marginBottom: 8 } },
            h('input', {
              value: winKw,
              onChange: (e) => setWinKw(e.target.value),
              placeholder: '锁定窗口关键词（如 PotPlayer / 游戏名）',
              style: {
                width: '100%', boxSizing: 'border-box', padding: '5px 8px', borderRadius: 6,
                background: 'var(--dsw-alias-bg-subtle, rgba(255,255,255,.06))', color: 'var(--dsw-alias-text-primary, #e8eefc)',
                border: '1px solid var(--dsw-alias-border-subtle, rgba(255,255,255,.16))', font: '12px/1.4 Segoe UI, system-ui, sans-serif',
              },
            }),
          ),
          h('div', { style: row },
            h('button', {
              style: btn(false, false, pushPaused),
              title: '手动暂停/恢复自动向会话推帧（避免刷屏堵住自己回消息）',
              onClick: () => {
                const next = !pushPaused
                setPushPaused(next)
                void run(next ? '/omnivision pause' : '/omnivision resume', 'pause')
              },
            }, pushPaused ? '▶ 恢复推送' : '⏸ 暂停推送'),
            h('button', {
              style: btn(ttsOn),
              title: ttsOn ? '语音播报已开启（点击关闭）' : '语音播报当前关闭（点击开启；直接调用 speak 工具也会自动开启）',
              onClick: () => {
                const next = !ttsOn
                setTtsOn(next)
                void run('/omnivision tts ' + (next ? 'on' : 'off'), 'tts')
              },
            }, ttsOn ? '🔊 语音:开' : '🔇 语音:关'),
            h('button', {
              style: btn(pttOn),
              title: '开启/关闭按住说话插话（默认 Right Alt，复用 SenseVoice）',
              onClick: () => {
                const next = !pttOn
                setPttOn(next)
                void run('/omnivision ptt ' + (next ? 'on ralt' : 'off'), 'ptt')
              },
            }, pttOn ? '🎙 连麦:开' : '🎙 连麦:关'),
          ),
          h('div', { style: row },
            h('button', {
              style: btn(false, true),
              title: '立即松开所有游戏按键并切回待机（全局热键 F12）',
              onClick: () => {
                setMode('passive')
                setPushPaused(false)
                void run('/omnivision stop', 'stop')
              },
            }, busy === 'stop' ? '急停中…' : '⛔ 急停(F12)'),
            h('button', {
              style: btn(danmakuOn),
              title: '开关底部鼠标穿透弹幕层（自动接收普通回复与追剧回复）',
              onClick: () => setDanmakuOn(!danmakuOn),
            }, danmakuOn ? '弹幕:开' : '弹幕:关'),
            h('button', {
              style: { ...btn(false), flex: 0.65 },
              title: '立刻弹出一条测试弹幕验证叠加层',
              onClick: () => {
                if (!danmakuOn) setDanmakuOn(true)
                pushDanmaku('✨ 弹幕层工作正常！（鼠标可穿透，自动过滤 [SILENT]）', true)
              },
            }, '测弹幕'),
            h('button', {
              style: { ...btn(false), flex: 0.45 },
              title: '切换弹幕字号（13/15/18px）',
              onClick: () => setDanmakuFont((f) => (f === 13 ? 15 : f === 15 ? 18 : 13)),
            }, danmakuFont + 'px'),
          ),
          h('div', { style: row }, PROFILES.map((p) => h('button', {
            key: p.id, style: btn(profile === p.id), title: p.hint,
            onClick: () => {
              syncProfile(p.id)
              void run('/omnivision profile ' + p.id, 'profile')
            },
          }, p.label))),
          h('div', { style: row },
            h('button', { style: btn(false), onClick: () => void run('/omnivision watch on', 'watch') }, busy === 'watch' ? '…' : '开余光'),
            h('button', { style: btn(false), onClick: () => void run('/omnivision watch off', 'watch') }, '关余光'),
            h('button', { style: btn(false), title: '立即打断当前朗读', onClick: () => void run('/omnivision tts stop', 'tts') }, '闭嘴打断'),
          ),
          last && h('div', { style: { opacity: .88, whiteSpace: 'pre-wrap', marginBottom: 6 } }, last),
          h('div', { style: { display: 'flex', justifyContent: 'space-between', opacity: .65 } },
            h('span', { onClick: () => void run('/omnivision status', 'status'), style: { cursor: 'pointer' } }, '同步状态'),
            h('span', { onClick: () => void run('/omnivision tts list', 'tts'), style: { cursor: 'pointer' } }, 'TTS预设'),
            h('span', { onClick: () => void run('/omnivision reset', 'reset'), style: { cursor: 'pointer' } }, '解急停'),
            h('span', { onClick: () => void run('/omnivision preset list', 'preset'), style: { cursor: 'pointer' } }, '预设'),
          ),
        ),
        h('div', { style: pillStyle, onClick: () => setOpen(!open), title: 'OmniVision 全感官伴侣面板' },
          h('span', { style: { width: 8, height: 8, borderRadius: 4, background: dotColor, display: 'inline-block' } }),
          h('span', null, pushPaused ? 'OmniVision · 已暂停' : (mode !== 'passive' ? 'OmniVision · ' + mode : 'OmniVision · ' + profile)),
        ),
      )
    }

    return {
      inject: ['slots', 'remote', 'remote.commands', 'remote.settings'],
      apply(ctx) {
        ctx.slots.inject('shell.overlay', function* () {
          yield ctx.slots.register({ name: 'shell.overlay', id: 'omnivision-panel', order: 900 }, (props) => h(Panel, { ...props, ctx }))
        })
      },
    }
  },
})
