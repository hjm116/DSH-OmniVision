/**
 * @local/dsh-omnivision —— 通用视觉层「照像机」
 *
 * 把 sidecar（Python：PIL 抓帧 + RapidOCR/ONNX 文字层 + 块差分 + 场景指纹缓存）
 * 包装成一个工具 `vision_look`：
 *   看一帧 → 返回「场景 + 带坐标的元素清单 + 变化区域 + 截图路径」，
 *   同一界面第二次直接走缓存（0 OCR，几十毫秒）。
 *
 * 设计取舍：
 *   - 只返回文本清单 + 截图路径；要真看图，用 read_image 读 frame 路径（按需，省 token）。
 *   - 点按不在这里重复实现：元素已带 center，直接喂 cv_act / coach_click。
 */

import { spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, renameSync, statSync, unlinkSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'

export const name = 'omnivision'

const HERE = dirname(fileURLToPath(import.meta.url))
const SIDECAR = join(HERE, 'sidecar', 'omnivisiond.py')
const CONFIG_FILE = join(HERE, 'omnivision.config.json')

/** 安装器写的本地配置（数据目录等）。没这个文件就用默认值。 */
function readFileConfig() {
  try {
    if (!existsSync(CONFIG_FILE)) return {}
    const data = JSON.parse(readFileSync(CONFIG_FILE, 'utf8'))
    return data && typeof data === 'object' ? data : {}
  } catch {
    return {}
  }
}

function readPromptFile(filename, fallback = '') {
  try {
    const p = join(HERE, 'prompts', filename)
    if (existsSync(p)) return String(readFileSync(p, 'utf8')).trim()
  } catch {}
  return fallback
}

export function isSilentReply(text) {
  const s = String(text ?? '').trim()
  return s === '' || /^\[\s*SILENT\s*\]$/i.test(s)
}

/**
 * 单调急停状态对账（纯函数，便于单测）：
 * - sidecar 报 true 或返回 EMERGENCY_STOPPED 错误 -> emergencyStopped = true；
 * - sidecar 报 false -> 绝不清除已置 true 的宿主标志；若宿主为 true 则标记 needsSidecarPush = true。
 */
export function reconcileEmergencyState(hostStopped, data) {
  const prev = hostStopped === true
  const raw =
    typeof data?.driver?.emergencyStopped === 'boolean'
      ? data.driver.emergencyStopped
      : typeof data?.companion?.driver?.emergencyStopped === 'boolean'
        ? data.companion.driver.emergencyStopped
        : typeof data?.emergencyStopped === 'boolean'
          ? data.emergencyStopped
          : null
  const errHit = /EMERGENCY_STOPPED/i.test(String(data?.error || ''))
  if (raw === true || errHit) {
    return { emergencyStopped: true, needsSidecarPush: false }
  }
  if (prev && raw === false) {
    return { emergencyStopped: true, needsSidecarPush: true }
  }
  return { emergencyStopped: prev, needsSidecarPush: false }
}

/**
 * 判定 sidecar HTTP 调用遇到网络错误时是否允许自动重试（v0.16.16）：
 * - /act（vision_action）全部键鼠动作禁止自动重试，避免第一次已执行导致重复点击/按键；
 * - /companion/game/act 仅 emergency_stop 允许重试，其余键鼠动作（tap/hold/mouse_rel/mouse_click/sequence/release_all）禁止重试；
 * - 显式传 retryOnNetErr === false 时一律不重试。
 */
export function shouldRetrySidecarCall(path, body, opts) {
  if (opts?.retryOnNetErr === false) return false
  const p = String(path || '')
  if (p.startsWith('/act')) return false
  if (p.startsWith('/companion/game/act') || p.startsWith('/companion/gamepad/act')) {
    const op = String(body?.action || '').trim().toLowerCase()
    return op === 'emergency_stop'
  }
  return true
}

/**
 * 宿主侧读取持久化急停文件（<dataDir>/emergency_stop.json）：
 * - 文件不存在 -> false；
 * - 文件存在且为 { emergencyStopped: false } -> false；
 * - 文件存在且为 true 或损坏无法解析 -> true（fail-closed，与 Python 侧 driver.py 一致）。
 */
export function readPersistedEmergencyStop(filePath) {
  if (!filePath || !existsSync(filePath)) return false
  try {
    const data = JSON.parse(readFileSync(filePath, 'utf8'))
    if (data && typeof data === 'object' && data.emergencyStopped === false) return false
    return true
  } catch {
    return true
  }
}

/**
 * 宿主侧原子写入持久化急停文件（确保 sidecar 不在时下的急停也能扛住 DSH 重启）。
 */
export function writePersistedEmergencyStop(filePath, reason = 'HOST_MANUAL') {
  if (!filePath) return { ok: false, error: 'missing estop filePath' }
  try {
    mkdirSync(dirname(filePath), { recursive: true })
    const payload = JSON.stringify({
      emergencyStopped: true,
      reason: String(reason || 'HOST_MANUAL'),
      ts: Math.round(Date.now()) / 1000,
      source: 'host',
    })
    const tmp = `${filePath}.tmp.${process.pid}.${randomUUID().slice(0, 8)}`
    writeFileSync(tmp, payload, 'utf8')
    renameSync(tmp, filePath)
    return { ok: true, path: filePath }
  } catch (e) {
    return { ok: false, error: String(e?.message ?? e) }
  }
}

export function clearPersistedEmergencyStop(filePath) {
  if (!filePath || !existsSync(filePath)) return { ok: true }
  try {
    unlinkSync(filePath)
    return { ok: true }
  } catch {
    try {
      writeFileSync(filePath, JSON.stringify({ emergencyStopped: false, ts: Math.round(Date.now()) / 1000 }), 'utf8')
      return { ok: true }
    } catch (e) {
      return { ok: false, error: String(e?.message ?? e) }
    }
  }
}

export function formatCompanionEvent(ev) {
  if (ev?.kind === 'ptt_voice') {
    const speech = String(ev?.transcript || '').trim()
    return `[用户语音插话]（${ev?.durationS ?? '?'}s｜窗口「${ev?.window || 'foreground'}」）：${speech}`
  }
  const mode = String(ev?.mode || 'watch')
  const isWatch = mode === 'watch'
  const tag = isWatch ? '[伴侣/追剧]' : `[伴侣/游戏:${mode}]`
  const lines = [
    `${tag} 窗口「${ev?.window || 'foreground'}」｜建议推理强度 reasoning_effort=${ev?.reasoningEffort ?? (isWatch ? 2 : 15)}｜本小时配额 ${ev?.budgetUsed ?? '?'}/${ev?.budgetMax ?? '?'}`,
  ]
  if (ev?.frame) {
    lines.push(
      isWatch
        ? `2x2时间序宫格图：${ev.frame}（请直接用原生视觉 read_image 查看）`
        : `最新游戏画面：${ev.frame}（请直接用原生视觉 read_image 查看；极小数值看不清时调 vision_ocr_crop）`,
    )
  }
  if (ev?.transcript) {
    lines.push(`近期台词/音频转写：\n${ev.transcript}`)
  }
  const proto = isWatch
    ? readPromptFile('watch_protocol.md')
    : readPromptFile('game_protocol.md')
  if (proto) {
    lines.push(`--- 感官协议 ---\n${proto.replaceAll('{{window_title}}', String(ev?.window || 'foreground'))}`)
  }
  if (Number(ev?.coalescedCount) > 1) {
    lines.unshift(`（已自动合并 ${ev.coalescedCount} 条积压画面，保留最新帧与完整台词，避免堵塞会话队列）`)
  }
  return lines.join('\n')
}

function isMessageLikeObj(obj) {
  if (!obj || typeof obj !== 'object') return false
  const m = unwrapEntryMessage(obj)
  if (!m || typeof m !== 'object') return false
  if (typeof m.role === 'string' || typeof m.author === 'string') return true
  if (Array.isArray(m.content) && m.content.some((b) => b && typeof b === 'object' && typeof b.type === 'string')) return true
  return false
}

function inspectObjectShape(obj, maxKeys = 24) {
  if (!obj || typeof obj !== 'object') return null
  let own = []
  let proto = []
  try {
    own = Object.getOwnPropertyNames(obj).filter((k) => k !== 'constructor').slice(0, maxKeys)
  } catch {}
  try {
    const p = Object.getPrototypeOf(obj)
    if (p && p !== Object.prototype) {
      proto = Object.getOwnPropertyNames(p)
        .filter((k) => k !== 'constructor' && typeof obj[k] === 'function')
        .slice(0, maxKeys)
    }
  } catch {}
  return { own, proto }
}

const SKIP_TRAVERSE_KEYS = new Set([
  'logger', 'log', 'ctx', 'root', 'parent', 'scope', 'runtime', 'effect', 'disposables',
  'config', 'schema', 'tools', 'commands', 'env', 'process', 'stdin', 'stdout', 'stderr',
  'socket', 'server', 'http', 'client', 'window', 'document',
])

const READ_CONTAINER_METHODS = [
  'getBranch',
  'getMessages',
  'getEntries',
  'getLeafPath',
  'getPath',
  'getHistory',
  'allEntries',
  'listEntries',
  'getSnapshot',
  'snapshot',
  'toJSON',
]

export function discoverSessionMessageContainers(roots, { maxDepth = 4, maxVisited = 400 } = {}) {
  const containers = []
  const seenObjects = new WeakSet()
  const seenContainers = new Set()
  const diagnostics = {}

  const rootList = Array.isArray(roots) ? roots : [{ label: 'session', value: roots }]
  const queue = []

  for (const r of rootList) {
    if (!r || !r.value || typeof r.value !== 'object') continue
    diagnostics[r.label] = inspectObjectShape(r.value)
    queue.push({ obj: r.value, path: r.label, depth: 0 })
  }

  let visitedCount = 0

  function registerIfContainer(val, owner, key, path) {
    if (!val || typeof val !== 'object') return false
    if (seenContainers.has(val)) return true

    if (Array.isArray(val)) {
      if (val.length > 0 && val.some((el) => isMessageLikeObj(el))) {
        seenContainers.add(val)
        containers.push({ kind: 'array', owner, key, list: val, path })
        return true
      }
      return false
    }

    if (val instanceof Map) {
      let hasMsg = false
      let checked = 0
      for (const v of val.values()) {
        if (isMessageLikeObj(v)) {
          hasMsg = true
          break
        }
        if (++checked >= 20) break
      }
      if (hasMsg) {
        seenContainers.add(val)
        containers.push({ kind: 'map', owner, key, map: val, path })
        return true
      }
      return false
    }

    // Check plain dictionary object (e.g. byId / entriesById / nodes map)
    let ownKeys = []
    try {
      ownKeys = Object.keys(val)
    } catch {
      return false
    }
    if (ownKeys.length > 0 && ownKeys.length <= 2000) {
      let msgHits = 0
      const sampleLimit = Math.min(ownKeys.length, 12)
      for (let i = 0; i < sampleLimit; i++) {
        if (isMessageLikeObj(val[ownKeys[i]])) msgHits += 1
      }
      if (msgHits > 0 && msgHits >= Math.ceil(sampleLimit * 0.5)) {
        seenContainers.add(val)
        containers.push({ kind: 'dict', owner, key, dict: val, path })
        return true
      }
    }
    return false
  }

  while (queue.length > 0 && visitedCount < maxVisited) {
    const { obj, path, depth } = queue.shift()
    if (!obj || typeof obj !== 'object') continue
    if (seenObjects.has(obj)) continue
    seenObjects.add(obj)
    visitedCount += 1

    // 1) Try zero-arg read methods on this object (depth <= 2 to avoid side effects deep inside)
    if (depth <= 2) {
      for (const mName of READ_CONTAINER_METHODS) {
        let fn = null
        try {
          fn = typeof obj[mName] === 'function' ? obj[mName] : null
        } catch {}
        if (!fn || fn.length > 0) continue
        try {
          const res = fn.call(obj)
          if (!res || typeof res !== 'object') continue
          const hit = registerIfContainer(res, null, null, `${path}.${mName}()`)
          if (!hit && depth + 1 <= maxDepth && !seenObjects.has(res)) {
            queue.push({ obj: res, path: `${path}.${mName}()`, depth: depth + 1 })
          }
        } catch {}
      }
    }

    // 2) Inspect own properties (including non-enumerable fields like _entries / #backing if exposed)
    let propNames = []
    try {
      propNames = Object.getOwnPropertyNames(obj)
    } catch {
      continue
    }
    for (const k of propNames) {
      if (k === 'constructor' || k === '__proto__' || SKIP_TRAVERSE_KEYS.has(k)) continue
      let val
      try {
        val = obj[k]
      } catch {
        continue
      }
      if (!val || typeof val !== 'object') continue
      if (typeof Buffer !== 'undefined' && Buffer.isBuffer(val)) continue
      if (ArrayBuffer.isView(val)) continue

      const childPath = `${path}.${k}`
      const hit = registerIfContainer(val, obj, k, childPath)
      if (!hit && depth + 1 <= maxDepth && !seenObjects.has(val)) {
        // Avoid walking inside individual content blocks or giant arrays of primitives
        if (Array.isArray(val) && val.length > 500) continue
        queue.push({ obj: val, path: childPath, depth: depth + 1 })
      }
    }
  }

  return { containers, diagnostics, visitedCount }
}

function getSessionMessageContainers(sess, extraOwners = []) {
  const roots = [{ label: 'session', value: sess }]
  if (Array.isArray(extraOwners)) {
    extraOwners.forEach((o, i) => {
      if (o && typeof o === 'object') roots.push({ label: `extra${i}`, value: o })
    })
  }
  const { containers } = discoverSessionMessageContainers(roots)
  return containers.map((c) => {
    if (c.kind === 'array') return c.list
    if (c.kind === 'map') return Array.from(c.map.values())
    if (c.kind === 'dict') return Object.values(c.dict)
    return []
  })
}

function unwrapEntryMessage(item) {
  if (!item || typeof item !== 'object') return null
  if (item.message && typeof item.message === 'object') return item.message
  if (item.data && typeof item.data === 'object' && (item.data.role || item.data.content)) return item.data
  return item
}

function extractTextFromMessageObj(m) {
  if (!m || typeof m !== 'object') return ''
  if (typeof m.content === 'string') return m.content.trim()
  if (Array.isArray(m.content)) {
    return m.content
      .filter((b) => b && (b.type === 'text' || b.type === 'output_text' || typeof b.text === 'string'))
      .map((b) => String(b.text || ''))
      .join(' ')
      .trim()
  }
  if (typeof m.text === 'string') return m.text.trim()
  return ''
}

export function extractLastAssistantFromSession(sess, extraOwners = []) {
  try {
    const lists = getSessionMessageContainers(sess, extraOwners)
    for (const list of lists) {
      if (!list.length) continue
      for (let i = list.length - 1; i >= 0; i--) {
        const m = unwrapEntryMessage(list[i])
        if (!m) continue
        const role = String(m.role || m.author || '').toLowerCase()
        if (role !== 'assistant' && role !== 'model') continue
        if (m.streaming || m.pending || m.isStreaming || m.status === 'streaming') return null
        const txt = extractTextFromMessageObj(m)
        if (!txt) continue
        const id = String(list[i]?.id || m.id || m.ts || m.createdAt || txt.slice(0, 48))
        return { id, text: txt }
      }
    }
  } catch {}
  return null
}

const IMAGE_PLACEHOLDER_TEXT = '[图片块已由 agent/pre-step 增量防毒拦截降级为文本占位，避免不兼容图片格式或纯文本模型报错；原图路径见相邻文本]'

/**
 * DSH 0.2.2-rc.5 deepseek 序列化器 (@deepseek-ai/dsh-llm-deepseek/lib/index.js serialize().input())
 * 仅认可 attachment-backed 图片块：{ type: 'image', attachment: { attachmentId } }。
 */
export function isAttachmentBackedImageBlock(blk) {
  if (!blk || typeof blk !== 'object') return false
  if (String(blk.type || '').toLowerCase() !== 'image') return false
  return Boolean(
    blk.attachment &&
      typeof blk.attachment.attachmentId === 'string' &&
      blk.attachment.attachmentId.trim() !== '',
  )
}

export function isIllegalImageBlock(blk) {
  if (!blk || typeof blk !== 'object') return false
  const t = String(blk.type || '').toLowerCase()
  if (t === 'image_url' || t === 'input_image') return true
  if (t === 'image' && !isAttachmentBackedImageBlock(blk)) return true
  return false
}

export function isAnyImageBlock(blk) {
  return isIllegalImageBlock(blk) || isAttachmentBackedImageBlock(blk)
}

/**
 * 通过 DSH `llm` 服务查询模型是否支持图像输入：
 *   调用：ctx.get('llm').resolveModelInfo(provider, model, signal)
 *   依据：DSH 自带包调用示例（经验收官补充转述，非运行时类型声明；具体返回类型标“未验证”）。
 *   规则（T3 修复）：DSH 类型注释表明能力字段缺省即“未知”，未知时不删除用户合法的 attachment 图片块；
 *   仅当返回值明确提供数组 `inputModalities` 且不含 `'image'` 时才判定为纯文本模型并降级；
 *   服务缺失、查询抛错或 `inputModalities` 缺省时一律保留用户合法图片块（非法裸 image_url 仍始终降级）。
 */
export async function resolveModelSupportsImage(getLlmService, modelSelection, signal) {
  const provider = modelSelection && typeof modelSelection === 'object' ? String(modelSelection.provider || '').trim() : ''
  const model = modelSelection && typeof modelSelection === 'object' ? String(modelSelection.model || '').trim() : ''
  const modelTag = `${provider || '?'}/${model || '?'}`
  try {
    const llm = typeof getLlmService === 'function' ? getLlmService() : getLlmService
    if (!llm || typeof llm.resolveModelInfo !== 'function' || !provider || !model) {
      return { supportsImage: true, definite: false, source: 'llm-unavailable-keep-image', modelTag }
    }
    const info = await llm.resolveModelInfo(provider, model, signal)
    if (!info || !Array.isArray(info.inputModalities)) {
      return { supportsImage: true, definite: false, source: 'inputModalities-undefined-keep-image', modelTag }
    }
    const supportsImage = info.inputModalities.includes('image')
    return {
      supportsImage,
      definite: true,
      source: supportsImage ? 'llm.resolveModelInfo' : 'llm.resolveModelInfo-text-only',
      modelTag,
    }
  } catch {
    return { supportsImage: true, definite: false, source: 'resolveModelInfo-error-keep-image', modelTag }
  }
}

export function rewriteMessagesForModel(messages, { downgradeAllImages = false } = {}) {
  if (!Array.isArray(messages) || messages.length === 0) {
    return {
      messages,
      changed: false,
      replacedBlocks: 0,
      rewrittenMessages: 0,
    }
  }
  let replacedBlocks = 0
  let rewrittenMessages = 0

  const nextMessages = messages.map((msg) => {
    if (!msg || typeof msg !== 'object') return msg
    const inner = unwrapEntryMessage(msg)
    if (!inner || !Array.isArray(inner.content)) return msg
    // UserMessage 是否必带 role 字段未验证：若显式为 assistant/model/system 则跳过，其余（含无 role）均检查 content
    const role = String(inner.role || inner.author || '').toLowerCase()
    if (role === 'assistant' || role === 'model' || role === 'system') return msg

    let msgChanged = false
    const nextContent = inner.content.map((blk) => {
      const shouldReplace = downgradeAllImages ? isAnyImageBlock(blk) : isIllegalImageBlock(blk)
      if (!shouldReplace) return blk
      msgChanged = true
      replacedBlocks += 1
      return { type: 'text', text: IMAGE_PLACEHOLDER_TEXT }
    })

    if (!msgChanged) return msg
    rewrittenMessages += 1
    if (inner === msg) {
      return { ...msg, content: nextContent }
    }
    const wrapKey = msg.message === inner ? 'message' : msg.data === inner ? 'data' : ''
    if (wrapKey) {
      return { ...msg, [wrapKey]: { ...inner, content: nextContent } }
    }
    return msg
  })

  return {
    messages: replacedBlocks > 0 ? nextMessages : messages,
    changed: replacedBlocks > 0,
    replacedBlocks,
    rewrittenMessages,
  }
}

function messagesContainAnyImage(messages) {
  let hasIllegal = false
  let hasAttachment = false
  for (const msg of messages) {
    if (!msg || typeof msg !== 'object') continue
    const inner = unwrapEntryMessage(msg)
    if (!inner || !Array.isArray(inner.content)) continue
    const role = String(inner.role || inner.author || '').toLowerCase()
    if (role === 'assistant' || role === 'model' || role === 'system') continue
    for (const blk of inner.content) {
      if (isIllegalImageBlock(blk)) hasIllegal = true
      else if (isAttachmentBackedImageBlock(blk)) hasAttachment = true
    }
  }
  return { hasIllegal, hasAttachment }
}

/**
 * DSH 0.2.2-rc.5 `agent/pre-step` 瀑布钩子工厂：
 *   签名出处：/dsh/node_modules/@deepseek-ai/dsh-agent/src/runtime-types.ts
 *     'agent/pre-step'(payload: { agent, messages: UserMessage[], turn, step, signal, modelSelection: Readonly<ModelSelection> }, next: () => Promise<PreStepDecision>): Promise<PreStepDecision>
 *   决策类型出处：同文件 PreStepDecision = { kind: 'reject' } | { kind: 'enter', messages: UserMessage[], startsRequestSeries?: true }
 *   守则出处：dsh-practices.md（先 await next()，不吞下游异常，改写时用 { ...decision, messages } 保留 startsRequestSeries）。
 */
export function createPreStepHandler({ stats = null, logger = null, getLlmService = null } = {}) {
  return async function handlePreStep(payload, next) {
    const decision = await next()
    if (decision?.kind !== 'enter' || !Array.isArray(decision.messages)) return decision
    try {
      if (stats) stats.preStepCalls = (stats.preStepCalls || 0) + 1
      const scan = messagesContainAnyImage(decision.messages)
      if (!scan.hasIllegal && !scan.hasAttachment) return decision

      let downgradeAllImages = false
      let modelTag = 'unknown'
      if (scan.hasAttachment) {
        const cap = await resolveModelSupportsImage(getLlmService, payload?.modelSelection, payload?.signal)
        downgradeAllImages = !cap.supportsImage
        modelTag = cap.modelTag
      }

      const res = rewriteMessagesForModel(decision.messages, { downgradeAllImages })
      if (!res.changed) return decision
      if (stats) {
        stats.preStepRewritten = (stats.preStepRewritten || 0) + res.replacedBlocks
        stats.preStepMessagesRewritten = (stats.preStepMessagesRewritten || 0) + res.rewrittenMessages
      }
      logger?.info?.(
        `omnivision agent/pre-step 增量防毒已降级 ${res.replacedBlocks} 个本轮图片块（${res.rewrittenMessages} 条消息，model=${modelTag}, textOnly=${downgradeAllImages}）`,
      )
      return { ...decision, messages: res.messages }
    } catch (e) {
      logger?.warn?.('omnivision agent/pre-step 异常（已原样放行）：' + String(e?.message ?? e))
      return decision
    }
  }
}

export function extractAttachmentId(ret) {
  if (!ret) return ''
  if (typeof ret === 'string' && ret.trim()) return ret.trim()
  if (typeof ret === 'object') {
    if (typeof ret.attachmentId === 'string' && ret.attachmentId.trim()) return ret.attachmentId.trim()
    if (typeof ret.id === 'string' && ret.id.trim()) return ret.id.trim()
    if (ret.attachment && typeof ret.attachment.attachmentId === 'string' && ret.attachment.attachmentId.trim()) {
      return ret.attachment.attachmentId.trim()
    }
    if (ret.data && typeof ret.data.attachmentId === 'string' && ret.data.attachmentId.trim()) {
      return ret.data.attachmentId.trim()
    }
  }
  return ''
}

/**
 * DSH 附件图片注册入口（v0.16.10：未验证，禁止猜测方法名与参数）。
 * 说明：DSH 0.2.2-rc.5 `attachments` 服务的 `saveImages` 参数类型尚未抽取验证；
 * 在拿到准确类型定义前不盲猜调用，统一安全降级为文本路径占位（绝不注入裸 image_url）。
 */
export async function registerDshImageAttachment(attachmentServices, _framePath, _buffer, _mediaType = 'image/jpeg') {
  const svcs = (Array.isArray(attachmentServices) ? attachmentServices : [attachmentServices]).filter(
    (s) => s && typeof s === 'object',
  )
  const methods = []
  for (const svc of svcs) {
    const shape = inspectObjectShape(svc, 20)
    for (const m of [...(shape?.own || []), ...(shape?.proto || [])]) {
      if (typeof svc[m] === 'function' && !methods.includes(m)) methods.push(m)
    }
  }
  return {
    ok: false,
    attachmentId: '',
    unverified: true,
    methods: methods.slice(0, 12),
    error: 'DSH attachments.saveImages 参数类型未验证，本版不猜测调用，已安全降级为文本路径占位（绝不注入裸 image_url）',
  }
}

export function coalesceCompanionEvents(evs) {
  if (!Array.isArray(evs) || evs.length <= 1) return Array.isArray(evs) ? evs : []
  const out = []
  let pendingFrame = null
  for (const ev of evs) {
    if (!ev) continue
    const kind = String(ev.kind || (ev.mode === 'watch' ? 'watch_frame' : 'game_frame'))
    if (kind === 'ptt_voice') {
      if (pendingFrame) {
        out.push(pendingFrame)
        pendingFrame = null
      }
      out.push(ev)
      continue
    }
    if (!pendingFrame) {
      pendingFrame = { ...ev, coalescedCount: Number(ev.coalescedCount) || 1 }
    } else {
      const oldTr = String(pendingFrame.transcript || '').trim()
      const newTr = String(ev.transcript || '').trim()
      pendingFrame = {
        ...pendingFrame,
        ...ev,
        frame: ev.frame || pendingFrame.frame || '',
        transcript: [oldTr, newTr].filter(Boolean).join('\n'),
        coalescedCount: (Number(pendingFrame.coalescedCount) || 1) + (Number(ev.coalescedCount) || 1),
      }
    }
  }
  if (pendingFrame) out.push(pendingFrame)
  return out
}


// ---------------------------------------------------------------- Config（settings 页自动渲染用）

const PROFILE_VALUES = ['energy', 'standard', 'performance']

function loadSchemastery() {
  try {
    const dir = process.env.DSH_PROFILE_DIR || join(homedir(), '.dsh', 'profiles', 'desktop')
    const requireFromProfile = createRequire(join(dir, 'package.json'))
    const mod = requireFromProfile('@deepseek-ai/schemastery')
    return mod && (mod.default || mod)
  } catch {
    return null
  }
}

const z = loadSchemastery()

//: profile 标 volatile：设置页改动后由 settings 服务走「不重载插件」的路径写回，
//: 我们通过 .get() 读实时值并同步给 sidecar。
export const Config = z
  ? z.object({
      profile: z
        .union([z.const('energy'), z.const('standard'), z.const('performance')])
        .volatile()
        .description('性能档位：energy 省电 / standard 标准 / performance 性能（云端识图由 allowCloud 单独控制）'),
      allowCloud: z
        .boolean()
        .default(false)
        .volatile()
        .description('是否允许将屏幕截图发往云端多模态模型（默认 false；未开启时任何档位和工具均禁止上云，只能由用户在插件配置中修改）'),
    })
  : undefined

const DEFAULT_DATA_DIR = join(homedir(), '.dsh', 'omnivision')

const DEFAULTS = {
  python: '',
  framesDir: '',
  dataDir: DEFAULT_DATA_DIR,
  bootTimeoutMs: 20000,
  callTimeoutMs: 60000,
  maxElements: 40,
  minScore: 0.5,
  profile: 'standard',
  allowCloud: false,
}

const LOOK_OUTPUT = {
  schema: {
    type: 'object',
    additionalProperties: true,
    properties: { text: { type: 'string' }, data: { type: 'object' } },
    required: ['text'],
  },
  render: (_args, value) => [{ type: 'text', text: String(value?.text ?? '') }],
}

function resolvePython(cfg) {
  if (cfg?.python) return cfg.python
  if (process.env.DSH_OMNIVISION_PYTHON) return process.env.DSH_OMNIVISION_PYTHON
  const venv = join(cfg?.dataDir || DEFAULTS.dataDir, 'venv', 'Scripts', 'python.exe')
  if (existsSync(venv)) return venv
  return process.platform === 'win32' ? 'python' : 'python3'
}

// ---------------------------------------------------------------- sidecar 进程

export function buildSidecarSpawnArgs(cfg) {
  const dataDir = String(cfg?.dataDir || DEFAULTS.dataDir).replace(/\\/g, '/')
  const args = [SIDECAR, '--port', '0', '--data-dir', dataDir]
  const rawProf = cfg?.runtime?.profile ?? (typeof cfg?.profile === 'string' ? cfg.profile : '')
  const profileArg = PROFILE_VALUES.includes(String(rawProf)) ? String(rawProf) : 'standard'
  args.push('--profile', profileArg)
  const allowCloudVal = cfg?.runtime ? cfg.runtime.allowCloud === true : cfg?.allowCloud === true
  if (allowCloudVal) args.push('--allow-cloud')
  args.push('--parent-pid', String(process.pid), '--watch-stdin')
  if (cfg?.framesDir) args.push('--frames-dir', String(cfg.framesDir).replace(/\\/g, '/'))
  return args
}

const SIDECAR_AUTO_RESTART_DELAYS_MS = [500, 1500, 3000, 5000, 8000]

export class Sidecar {
  constructor(log, cfg) {
    this.log = log
    this.cfg = cfg
    this.proc = undefined
    this.port = 0
    this.childPid = 0
    this.token = ''
    this.bootCount = 0
    this._processExitListener = null
    this.onBoot = null
    this.onRestart = null
    this.onUnexpectedExit = null
    this.bootEmergencyStopped = false
    this.screen = undefined
    this.stderr = ''
    this.starting = undefined
    this.disposed = false
    this.lastBootError = ''
    this.lastExitInfo = null
    this.hotkeyWarning = ''
    this.consecutiveCrashCount = 0
    this._bootTimer = null
    this._autoRestartTimer = null
    this._stableTimer = null
    this.python = resolvePython(cfg)
  }

  get base() {
    return `http://127.0.0.1:${this.port}`
  }

  get alive() {
    return Boolean(this.port && !this.starting && this.proc && this.proc.exitCode === null && !this.disposed)
  }

  _clearTimers() {
    if (this._bootTimer) {
      clearTimeout(this._bootTimer)
      this._bootTimer = null
    }
    if (this._autoRestartTimer) {
      clearTimeout(this._autoRestartTimer)
      this._autoRestartTimer = null
    }
    if (this._stableTimer) {
      clearTimeout(this._stableTimer)
      this._stableTimer = null
    }
  }

  /** 非阻塞后台拉起（供插件加载与意外退出自动恢复调用）；绝不向外抛错影响宿主或普通对话。 */
  startInBackground(reason = 'plugin-load') {
    if (this.disposed) return Promise.resolve(false)
    return this.ensure()
      .then(() => {
        if (this.disposed) return false
        const hadWarn = Boolean(this.hotkeyWarning)
        this.hotkeyWarning = ''
        this.lastBootError = ''
        if (hadWarn || reason === 'auto-restart') {
          this.log?.info?.(`omnivision: sidecar 已就绪（${reason}），全局 F12 急停热键可用`)
        }
        return true
      })
      .catch((err) => {
        if (this.disposed) return false
        const emsg = String(err?.message ?? err)
        this.lastBootError = emsg
        this.hotkeyWarning = `⚠ 视觉 sidecar 启动失败（${reason}），急停热键不可用：${emsg}`
        this.log?.warn?.('omnivision: ' + this.hotkeyWarning)
        return false
      })
  }

  _scheduleAutoRestart(exitDesc) {
    if (this.disposed) return
    if (this._autoRestartTimer) return
    const maxAttempts = SIDECAR_AUTO_RESTART_DELAYS_MS.length
    if (this.consecutiveCrashCount > maxAttempts) {
      this.hotkeyWarning = `⚠ 视觉 sidecar 连续意外退出 ${this.consecutiveCrashCount} 次（最近 ${exitDesc}），已停止自动拉起，急停热键不可用（已失效）；请检查 Python 环境或重启 DSH。`
      this.log?.warn?.('omnivision: ' + this.hotkeyWarning)
      return
    }
    const delayMs = SIDECAR_AUTO_RESTART_DELAYS_MS[Math.max(0, this.consecutiveCrashCount - 1)]
    this._autoRestartTimer = setTimeout(() => {
      this._autoRestartTimer = null
      if (this.disposed) return
      this.log?.info?.(`omnivision: 正在自动拉起意外退出的 sidecar（第 ${this.consecutiveCrashCount}/${maxAttempts} 次重试）`)
      void this.ensure()
        .then(() => {
          if (this.disposed) return
          this.hotkeyWarning = ''
          this.lastBootError = ''
          this.log?.info?.('omnivision: 视觉 sidecar 已自动拉起，全局 F12 急停热键恢复可用')
        })
        .catch((err) => {
          if (this.disposed) return
          const emsg = String(err?.message ?? err)
          this.lastBootError = emsg
          this.consecutiveCrashCount += 1
          this.hotkeyWarning = `⚠ 视觉 sidecar 意外退出后自动拉起失败，急停热键不可用：${emsg}`
          this.log?.warn?.('omnivision: ' + this.hotkeyWarning)
          this._scheduleAutoRestart(`restart-failed: ${emsg.slice(0, 120)}`)
        })
    }, delayMs)
    if (this._autoRestartTimer && typeof this._autoRestartTimer.unref === 'function') {
      this._autoRestartTimer.unref()
    }
  }

  async ensure() {
    if (this.disposed) throw new Error('sidecar 已卸载停止')
    if (this.starting) return this.starting
    if (this.port && this.proc && this.proc.exitCode === null) return this
    this.starting = this._start().finally(() => {
      this.starting = undefined
    })
    return this.starting
  }

  async _start() {
    if (this.disposed) throw new Error('sidecar 已卸载停止')
    if (this._autoRestartTimer) {
      clearTimeout(this._autoRestartTimer)
      this._autoRestartTimer = null
    }
    if (!existsSync(SIDECAR)) throw new Error(`sidecar 脚本不存在：${SIDECAR}`)
    const python = this.python
    if (!existsSync(python) && python !== 'python' && python !== 'python3') {
      throw new Error(`找不到 Python：${python}（可用 DSH_OMNIVISION_PYTHON 指定）`)
    }
    const args = buildSidecarSpawnArgs(this.cfg)
    this.log?.info?.(`启动视觉 sidecar：${python} ${args.join(' ')}`)
    const proc = spawn(python, args, { cwd: HERE, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'] })
    proc._ovIntentionalStop = false
    proc._ovReady = false
    proc._ovChildPid = 0
    proc.stdin?.on?.('error', () => {})
    this.proc = proc
    if (!this._processExitListener) {
      this._processExitListener = () => {
        try { this.stop({ permanent: true, syncOnly: true }) } catch {}
      }
      try { process.once('exit', this._processExitListener) } catch {}
    }
    proc.stderr?.on('data', (chunk) => {
      this.stderr = (this.stderr + String(chunk)).slice(-6000)
    })

    let onBootStdout
    let onBootError
    let onBootExit
    const first = await new Promise((resolve, reject) => {
      let buf = ''
      let settled = false
      const finish = (fn, val) => {
        if (settled) return
        settled = true
        if (this._bootTimer) {
          clearTimeout(this._bootTimer)
          this._bootTimer = null
        }
        if (onBootStdout) proc.stdout?.removeListener('data', onBootStdout)
        if (onBootError) proc.removeListener('error', onBootError)
        if (onBootExit) proc.removeListener('exit', onBootExit)
        fn(val)
      }
      this._bootTimer = setTimeout(
        () => finish(reject, new Error(`sidecar 启动超时（${this.cfg?.bootTimeoutMs ?? DEFAULTS.bootTimeoutMs}ms）。stderr：${this.stderr.slice(-800)}`)),
        this.cfg?.bootTimeoutMs ?? DEFAULTS.bootTimeoutMs,
      )
      if (this._bootTimer && typeof this._bootTimer.unref === 'function') this._bootTimer.unref()
      onBootStdout = (chunk) => {
        buf += String(chunk)
        const idx = buf.indexOf('\n')
        if (idx >= 0) finish(resolve, buf.slice(0, idx).trim())
      }
      onBootError = (err) => finish(reject, new Error(`无法启动 python（${python}）：${err.message}`))
      onBootExit = (code, signal) => {
        if (this.disposed || proc._ovIntentionalStop) {
          finish(reject, new Error('sidecar 已停止'))
        } else {
          finish(reject, new Error(`sidecar 启动即退出（code=${code}, signal=${signal}）。stderr：${this.stderr.slice(-800)}`))
        }
      }
      proc.stdout?.on('data', onBootStdout)
      proc.once('error', onBootError)
      proc.once('exit', onBootExit)
    })

    if (this.disposed || proc._ovIntentionalStop) {
      try { proc.kill() } catch {}
      throw new Error('sidecar 已停止')
    }

    let info
    try {
      info = JSON.parse(first)
    } catch {
      try { proc.kill() } catch {}
      throw new Error(`sidecar 启动输出无法解析：${String(first).slice(0, 300)}`)
    }
    this.port = info.port
    this.childPid = Number(info.pid) || 0
    proc._ovReady = true
    proc._ovChildPid = this.childPid
    this.token = String(info.token || '')
    this.screen = info.screen
    this.codeMtime = Number(info.codeMtime) || 0
    this.bootCount += 1
    this.bootEmergencyStopped = info.emergencyStopped === true
    this.lastBootError = ''
    this.hotkeyWarning = ''
    this.log?.info?.(`视觉 sidecar 就绪：端口 ${this.port}，屏幕 ${(info.screen || []).join('x')}，加载 ${info.bootMs}ms（第 ${this.bootCount} 次启动${this.bootEmergencyStopped ? '，已从磁盘恢复急停锁定' : ''}）`)

    // 进程稳定存活 15 秒后重置连续崩溃计数
    if (this._stableTimer) clearTimeout(this._stableTimer)
    this._stableTimer = setTimeout(() => {
      this._stableTimer = null
      if (this.proc === proc && !this.disposed) this.consecutiveCrashCount = 0
    }, 15000)
    if (this._stableTimer && typeof this._stableTimer.unref === 'function') this._stableTimer.unref()

    // 监听运行期意外退出：标记热键失效并自动尝试拉起
    proc.once('exit', (code, signal) => {
      if (this._stableTimer) {
        clearTimeout(this._stableTimer)
        this._stableTimer = null
      }
      if (this.proc === proc) {
        this.proc = undefined
        this.port = 0
        this.childPid = 0
        this.token = ''
      }
      if (this.disposed || proc._ovIntentionalStop) return
      this.lastExitInfo = { code, signal, at: Date.now() }
      this.consecutiveCrashCount += 1
      const exitDesc = `code=${code ?? 'null'}, signal=${signal ?? 'null'}`
      this.hotkeyWarning = `⚠ 视觉 sidecar 意外退出（${exitDesc}），急停热键暂时失效，正在自动拉起…`
      this.log?.warn?.('omnivision: ' + this.hotkeyWarning)
      if (typeof this.onUnexpectedExit === 'function') {
        try { this.onUnexpectedExit({ code, signal, crashCount: this.consecutiveCrashCount }) } catch {}
      }
      this._scheduleAutoRestart(exitDesc)
    })

    // 每次启动（含首次启动与任意失败/崩溃后重启）都在放行任何请求前执行 onBoot 同步/补发急停
    if (typeof this.onBoot === 'function') {
      try {
        await this.onBoot(this, info)
      } catch (bootSyncErr) {
        this.stop()
        throw bootSyncErr
      }
    }
    if (this.bootCount > 1 && typeof this.onRestart === 'function') {
      try {
        await this.onRestart(this, info)
      } catch (restoreErr) {
        this.stop()
        throw restoreErr
      }
    }
    return this
  }

  async _rawCall(path, body, timeoutMs, opts) {
    const headers = {}
    if (this.token) headers.authorization = `Bearer ${this.token}`
    const effCloud =
      typeof opts?.allowCloud === 'boolean'
        ? opts.allowCloud
        : typeof this.cfg?.readLiveAllowCloud === 'function'
          ? this.cfg.readLiveAllowCloud()
          : this.cfg?.runtime?.allowCloud === true
    headers['x-omnivision-allow-cloud'] = effCloud ? '1' : '0'
    const init = body === undefined
      ? { method: 'GET', headers }
      : { method: 'POST', headers: { ...headers, 'content-type': 'application/json' }, body: JSON.stringify(body) }
    const limit = timeoutMs ?? (this.cfg?.callTimeoutMs ?? DEFAULTS.callTimeoutMs)
    const res = await fetch(this.base + path, { ...init, signal: AbortSignal.timeout(limit) })
    const text = await res.text()
    let data
    try {
      data = text ? JSON.parse(text) : {}
    } catch {
      throw new Error(`视觉 sidecar 返回非 JSON（${path}）：${text.slice(0, 300)}`)
    }
    if (!res.ok || (data.ok === false && opts?.allowNotOk !== true)) {
      throw new Error(`视觉失败（${path}）：${data.error ?? text.slice(0, 300)}`)
    }
    return data
  }

  async call(path, body, timeoutMs, opts) {
    await this.ensure()
    const headers = {}
    if (this.token) headers.authorization = `Bearer ${this.token}`
    const effCloud =
      typeof opts?.allowCloud === 'boolean'
        ? opts.allowCloud
        : typeof this.cfg?.readLiveAllowCloud === 'function'
          ? this.cfg.readLiveAllowCloud()
          : this.cfg?.runtime?.allowCloud === true
    headers['x-omnivision-allow-cloud'] = effCloud ? '1' : '0'
    const init = body === undefined
      ? { method: 'GET', headers }
      : { method: 'POST', headers: { ...headers, 'content-type': 'application/json' }, body: JSON.stringify(body) }
    const limit = timeoutMs ?? (this.cfg?.callTimeoutMs ?? DEFAULTS.callTimeoutMs)
    const allowRetry = shouldRetrySidecarCall(path, body, opts)
    let res
    for (let attempt = 0; attempt < (allowRetry ? 2 : 1); attempt++) {
      try {
        if (this.token) init.headers.authorization = `Bearer ${this.token}`
        res = await fetch(this.base + path, { ...init, signal: AbortSignal.timeout(limit) })
        break
      } catch (err) {
        const msg = String(err?.message ?? err)
        const isTransient = /fetch failed|ECONNREFUSED|ECONNRESET|UND_ERR_SOCKET|socket/i.test(msg)
        if (attempt === 0 && allowRetry && isTransient) {
          if (!this.proc || this.proc.exitCode !== null) this.port = 0
          await new Promise((r) => setTimeout(r, 300))
          await this.ensure()
          continue
        }
        throw new Error(`视觉 sidecar 调用失败（${path}）：${msg}。stderr：${this.stderr.slice(-400)}`)
      }
    }
    const text = await res.text()
    let data
    try {
      data = text ? JSON.parse(text) : {}
    } catch {
      throw new Error(`视觉 sidecar 返回非 JSON（${path}）：${text.slice(0, 300)}`)
    }
    if (!res.ok || (data.ok === false && opts?.allowNotOk !== true)) {
      throw new Error(`视觉失败（${path}）：${data.error ?? text.slice(0, 300)}`)
    }
    return data
  }

  _killProcessTree(launcherPid, childPid) {
    const pids = Array.from(new Set([launcherPid, childPid].filter((p) => Number.isInteger(p) && p > 0)))
    if (!pids.length) return
    if (process.platform === 'win32') {
      for (const pid of pids) {
        try {
          const tk = spawn('taskkill', ['/PID', String(pid), '/T', '/F'], {
            windowsHide: true,
            stdio: 'ignore',
          })
          tk.on('error', () => {})
          if (typeof tk.unref === 'function') tk.unref()
        } catch {}
        try { process.kill(pid) } catch {}
      }
    } else {
      for (const pid of pids) {
        try { process.kill(pid, 'SIGTERM') } catch {}
      }
      const hard = setTimeout(() => {
        for (const pid of pids) {
          try { process.kill(pid, 'SIGKILL') } catch {}
        }
      }, 200)
      if (typeof hard.unref === 'function') hard.unref()
    }
  }

  stop(opts = {}) {
    if (opts && opts.permanent) {
      this.disposed = true
      if (this._processExitListener) {
        try { process.removeListener('exit', this._processExitListener) } catch {}
        this._processExitListener = null
      }
    }
    this._clearTimers()
    const proc = this.proc
    const launcherPid = proc?.pid || 0
    const childPid = proc?._ovChildPid || this.childPid || 0
    this.port = 0
    this.childPid = 0
    this.token = ''
    this.proc = undefined
    if (!proc) return
    proc._ovIntentionalStop = true
    try { proc.stdin?.end?.() } catch {}
    try { proc.stdin?.destroy?.() } catch {}
    if (opts && opts.syncOnly) {
      // Item 3 (syncOnly): 对已就绪 sidecar 仅关闭 stdin 管道，交由 stdin-EOF + --parent-pid 双看门狗
      // 自主冻结并松键后体面退出，不再立即 process.kill；仅对尚未就绪的残留启动句柄做同步清理。
      if (!proc._ovReady) {
        for (const pid of new Set([childPid, launcherPid])) {
          if (pid > 0) {
            try { process.kill(pid) } catch {}
          }
        }
      }
      return
    }
    if (!proc._ovReady) {
      this._killProcessTree(launcherPid, childPid)
      return
    }
    let exited = proc.exitCode !== null
    if (exited) return
    const fallbackTimer = setTimeout(() => {
      if (!exited && proc.exitCode === null) {
        this._killProcessTree(launcherPid, childPid)
      }
    }, 250)
    if (typeof fallbackTimer.unref === 'function') fallbackTimer.unref()
    proc.once('exit', () => {
      exited = true
      clearTimeout(fallbackTimer)
    })
  }
}

// ---------------------------------------------------------------- 渲染

const arr = (v) => (Array.isArray(v) ? v : [])

function renderLook(args, d) {
  const els = arr(d.elements)
  const changes = arr(d.changes)
  const stats = d.stats && typeof d.stats === 'object' ? d.stats : {}
  const ocrOn = args?.ocr !== false
  const iconN = els.filter((e) => e.source === 'icon').length
  const hotN = els.filter((e) => e.interactive).length
  const mixed = `（文字 ${els.length - iconN} / 图标 ${iconN}，可点 ${hotN}）`
  const head = [
    `场景 ${d.scene || 'unknown'}`,
    `元素 ${els.length}${mixed}${ocrOn ? `（原始 ${stats.rawCount ?? '?'} 块）` : '（本次没跑 OCR）'}`,
    `变化 ${changes.length} 块`,
    d.cached ? '缓存命中' : (d.forced || stats.forced ? '强制重解析' : '新解析'),
    `${d.elapsedMs}ms`,
  ].join('｜')

  const lines = [head]
  if (changes.length) {
    const top = changes.slice(0, 3).map((c) => `${c.box?.join(',')}(${Math.round((c.score ?? 0) * 100)}%)`)
    lines.push(`变化区域：${top.join('  ')}${changes.length > 3 ? ` …共 ${changes.length} 块` : ''}`)
  }
  if (els.length) {
    lines.push('元素（box = x,y,w,h；中心点可直接喂 cv_act）：')
    for (const e of els) {
      const star = e.interactive ? '*' : ' '
      const c = e.center ? `中心(${e.center[0]},${e.center[1]})` : ''
      const label = e.source === 'icon' ? '(无字图标)' : `「${e.label}」`
      const low = e.score != null && e.score < 0.75 ? ` ?${Math.round(e.score * 100)}` : ''
      lines.push(`${star}${e.id} (${(e.box || []).join(',')}) ${c} ${label}${low}`)
    }
  } else {
    lines.push('这一帧没读到文字元素（可能是纯图标界面，或 OCR 被关了）。')
  }
  lines.push(`帧：${d.frame || '(没存)'}　（要真看图：read_image 这个路径）`)
  if (d.markedFrame) lines.push(`标注图：${d.markedFrame}　（带 id，可拿去 vision_understand{frame:"…"} 问答引用）`)
  if (!d.cached && stats.ocrMs) {
    const iconPart = stats.iconsMs
      ? ` / 图标 ${stats.iconsMs}ms（${stats.iconEngine || '?'}：并入控件 ${stats.iconsBlended ?? 0} 个，独立图标 ${stats.iconsStandalone ?? 0} 个）`
      : ''
    const cachePart = stats.cache === 'boxes' ? `｜框缓存命中（${stats.boxHit ?? '?'} 框，0 次识别）` : ''
    lines.push(`耗时明细：抓帧 ${stats.grabMs}ms / 检测 ${stats.detMs}ms / 识别 ${stats.recMs}ms${iconPart}${cachePart}`)
  }
  return lines.join('\n')
}

function renderUiTree(args, d) {
  const els = arr(d.elements)
  const win = d.window && typeof d.window === 'object' ? d.window : {}
  const stats = d.stats && typeof d.stats === 'object' ? d.stats : {}
  const uiaN = els.filter((e) => e.source === 'uia').length
  const ocrN = els.filter((e) => e.source === 'ocr').length

  if (d.source === 'ocr') {
    const head = `UIA 无树 → 回退 OCR｜${d.fallback || '未知原因'}｜元素 ${els.length}｜${d.elapsedMs}ms`
    const lines = [head]
    if (win.title) lines.push(`窗口：${win.title}${win.app ? `（${win.app}）` : ''}`)
    for (const e of els.slice(0, 40)) {
      const c = e.center ? `中心(${e.center[0]},${e.center[1]})` : ''
      lines.push(`${e.id} (${(e.box || []).join(',')}) ${c} 「${e.label}」`)
    }
    if (els.length > 40) lines.push(`…共 ${els.length} 个，只列前 40`)
    if (d.frame) lines.push(`帧：${d.frame}`)
    return lines.join('\n')
  }

  const head = [
    `UIA 树｜节点 ${stats.nodes ?? '?'}（可交互 ${uiaN}${ocrN ? ` + OCR 补 ${ocrN}` : ''}）`,
    `${d.elapsedMs}ms（预算 ${d.budgetMs}ms，depth ${d.depth ?? '?'}）`,
    d.truncated ? '⚠ 超预算已截断' : '完整',
    `uiautomation ${d.uiaVersion || '?'}`,
  ].join('｜')
  const lines = [head]
  if (d.note) lines.push(`⚠ ${d.note}`)
  if (win.title) lines.push(`窗口：${win.title}${win.app ? `（${win.app}）` : ''}${win.pid ? ` pid ${win.pid}` : ''}`)
  const actMap = new Map(arr(d.actions).map((x) => [x.id, x]))
  for (const e of els.slice(0, 60)) {
    const en = e.enabled === false ? '✗禁用' : e.enabled === true ? '✓' : '?'
    const sel = e.selected === null || e.selected === undefined ? '未知' : e.selected ? '选中' : '未选'
    const focus = e.focus === true ? '有焦点' : ''
    const act = actMap.get(e.id)
    const actTxt = act ? (act.blocked ? '动作=禁用' : `动作=${act.action}`) : ''
    const label = e.name ? `「${e.name}」` : '(无名)'
    lines.push(`${e.id} ${e.role} (${(e.box || []).join(',')}) 中心(${(e.center || []).join(',')}) ${en} 选中=${sel}${actTxt ? ' ' + actTxt : ''}${focus ? ' ' + focus : ''} ${label}`)
  }
  if (els.length > 60) lines.push(`…共 ${els.length} 个，只列前 60`)

  const rels = arr(d.relations)
  if (d.relationsSkipped === 'too_many') {
    lines.push('关系：元素超过 30 个，已跳过（relationsSkipped: too_many）')
  } else if (rels.length) {
    const shown = rels.slice(0, 10).map((r) =>
      r.rel === 'labelFor' ? `${r.label} → ${r.b}（labelFor, gap ${r.gap}）` : `${r.a} ${r.rel} ${r.b}（gap ${r.gap}）`)
    lines.push(`关系（${rels.length} 条）：${shown.join('；')}${rels.length > 10 ? ' …' : ''}`)
  }
  const unresolved = arr(d.labelForUnresolved)
  if (unresolved.length) lines.push(`⚠ 标签未识别：${unresolved.join(', ')}（不猜，按未知处理）`)
  return lines.join('\n')
}

function renderAsk(args, d) {
  const usage = d.usage && typeof d.usage === 'object' ? d.usage : {}
  const tokens = usage.total_tokens ? `｜tokens ${usage.prompt_tokens ?? '?'}/${usage.completion_tokens ?? '?'}（总 ${usage.total_tokens}）` : ''
  const q = d.question || args?.question || ''
  const status = d.refused ? '拒绝' : d.cached ? '缓存命中（0 请求）' : `${d.elapsedMs ?? '?'}ms`
  const head = `问答模式｜后端 ${d.backend || '?'}｜${status}${d.refused ? '' : tokens}`

  if (d.refused) {
    return [head, `Q: ${q}`, `A: 无法回答 —— ${d.reason || '这个后端不支持问答'}`].join('\n')
  }
  if (d.degraded) {
    return [head, `Q: ${q}`, `A: （失败）${d.error || '模型调用失败'}`, `帧：${d.frame || '(没存)'}`].join('\n')
  }
  return [
    head,
    `Q: ${q}`,
    `A: ${d.answer || '(模型没给回答)'}`,
    `帧：${d.frame || '(没存)'}`,
  ].join('\n')
}

function renderUnderstand(args, d) {
  const els = arr(d.elements)
  const confirmed = els.filter((e) => e.confident)
  const usage = d.usage && typeof d.usage === 'object' ? d.usage : {}
  const tokens = usage.total_tokens ? `tokens ${usage.prompt_tokens ?? '?'}/${usage.completion_tokens ?? '?'}（总 ${usage.total_tokens}）` : ''
  const head = [
    `场景 ${d.scene || 'unknown'}`,
    d.summary ? `「${d.summary}」` : '',
    `元素 ${els.length}｜模型确认 ${confirmed.length}`,
    `后端 ${d.backend || '?'}`,
    d.cached ? '语义缓存命中（0 请求）' : (d.backend === 'off' ? '没发请求（off）' : '本轮请求过模型'),
    `${d.elapsedMs}ms`,
  ].filter(Boolean).join('｜')

  const lines = [head]
  if (d.degraded) {
    const why = d.error || '模型调用失败'
    lines.push(`⚠ 降级：${why}——下面是原始 OCR 结果，没清洗`)
  }
  if (arr(d.attempts).length) {
    lines.push(`回退过程：${arr(d.attempts).map((x) => `${x.backend} 失败（${String(x.error || '').slice(0, 60)}）`).join(' → ')}`)
  }
  if (els.length) {
    lines.push('元素（✓ = 模型对照截图确认过；无 ✓ = 原样保留）：')
    for (const e of els) {
      const mark = e.confident ? '✓' : ' '
      const c = e.center ? `中心(${e.center[0]},${e.center[1]})` : ''
      const label = e.source === 'icon' ? '(无字图标)' : `「${e.label}」`
      lines.push(`${mark}${e.id} (${(e.box || []).join(',')}) ${c} ${label}`)
    }
  } else {
    lines.push('这一帧没读到文字元素。')
  }
  lines.push(`帧：${d.frame || '(没存)'}　${d.model ? `模型 ${d.model}` : ''}${tokens ? `｜${tokens}` : ''}`)
  if (!d.cached && d.latencyMs != null) lines.push(`模型耗时 ${d.latencyMs}ms（总耗时含截图+OCR）`)
  return lines.join('\n')
}

function renderStatus(d) {
  const ocr = d.ocr || {}
  const cache = d.cache || {}
  const sem = d.semantic || {}
  const semCache = sem.cache || {}
  const loc = sem.local || {}
  return [
    `视觉层就绪方式：${ocr.ready ? 'RapidOCR/ONNX' : '未加载'}`,
    `屏幕：${(d.screen || []).join('x')}（原点 ${(d.origin || []).join(',')}）｜Python ${d.python}`,
    `OCR 初始化：${ocr.initMs}ms｜宽高比钳制 ${ocr.maxWhRatio}`,
    ...(ocr.cache
      ? [
          `OCR 缓存：命中率 ${ocr.cache.hitRate ?? 0}%（命中 ${ocr.cache.cacheHits ?? 0} 次 / 全量 ${ocr.cache.fullRuns ?? 0} 次）｜det ${ocr.cache.detLimit ?? '?'}｜框缓存 ${ocr.cache.entries ?? 0} 条`,
        ]
      : []),
    `元素缓存：${cache.size}/${cache.cap} 条，命中 ${cache.hits}，未命中 ${cache.misses}`,
    `语义后端：${sem.backend || '?'}｜本地 ${loc.healthy ? '就绪' : '未起'}（${loc.endpoint || '?'}）｜启动 ${loc.bootMs ?? '?'}ms`,
    `云端：${d.allowCloud ? '已授权(allowCloud=true)' : '已禁用(allowCloud=false)'}｜模型 ${sem.model || '?'}｜key ${sem.keyPresent ? '已就绪' : '缺失'}（${sem.keySource}）｜云端请求 ${d.cloudCalls ?? sem.cloudCalls ?? 0} 次（总语义 ${sem.calls ?? 0} 次、失败 ${sem.errors ?? 0} 次）`,
    ...(d.usage && d.usage.budget
      ? [
          `本月模型：调用 ${d.usage.cloudCalls ?? 0} 次｜tokens ≈ ${d.usage.totalTokens ?? 0}｜≈ ${d.usage.budget.estimatedCredits ?? 0} / ${d.usage.budget.monthlyCredits ?? 20000} Credits（${d.usage.budget.percent ?? 0}%）`,
          ...(d.usage.budget.warn
            ? [`⚠ 套餐用量已到 ${d.usage.budget.percent}%（本地估算：tokens/${d.usage.budget.tokensPerCredit}；官方无用量 API，数字偏大说明该省着用了）`]
            : []),
        ]
      : []),
    `ONNX 线程：${(d.onnx || {}).threads ?? '?'}（${(d.onnx || {}).source === 'env' ? '环境变量' : '自动'}，${(d.onnx || {}).cpuCount ?? '?'} 核）`,
    d.configProfile
      ? `档位：配置 ${d.configProfile}｜实际生效 ${d.appliedProfile || d.profile || '?'}${d.profileMismatch ? ' ⚠ 不一致' : ''}`
      : `档位：${['energy', 'standard', 'performance'].includes(String(d.profile)) ? d.profile : 'standard'}` + `（watch ${({ energy: 5, standard: 2, performance: 1 })[String(d.profile)] ?? 2}s + textTrack ${String(d.profile) === 'energy' ? 'off' : 'on'}` + `｜语义默认 ${String(d.profile) === 'energy' ? 'off' : String(d.profile) === 'performance' ? (d.allowCloud ? 'cloud' : 'local(allowCloud=false)') : 'local'}）`,
    `图标层：${(d.icons || {}).modelPresent ? 'OmniParser ONNX 就绪' : '模型缺失（会退 OpenCV）'}｜${(d.icons || {}).modelPath || ''}`,
    `结构层：${(d.uia || {}).available ? `uiautomation ${(d.uia || {}).version} 就绪` : 'UIA 不可用（会回退 OCR）'}｜钉死 ${(d.uia || {}).pin || '2.0.29'}`,
    `语义缓存：${semCache.size ?? 0}/${semCache.cap ?? 0} 条，命中 ${semCache.hits ?? 0}，未命中 ${semCache.misses ?? 0}`,
    `本次进程：调用 ${d.calls} 次，已运行 ${d.uptimeS}s`,
    ...(d.companion
      ? [
          `伴侣底座：模式 ${d.companion.mode || 'passive'}｜窗口锁 ${d.companion.lockedTitle || d.companion.windowMatch || '无'}｜采集 ${d.companion.sensor?.backend || 'pil'}｜音频 ${d.companion.audio?.running ? d.companion.audio.asrEngine : '未启'}｜TTS ${d.companion.tts?.enabled ? d.companion.tts.preset : '关'}｜PTT ${d.companion.ptt?.enabled ? d.companion.ptt.hotkey : '关'}｜急停 ${d.companion.driver?.emergencyStopped ? '已触发' : '正常'}｜本小时配额 ${d.companion.budget?.usedThisHour ?? 0}/${d.companion.budget?.maxPerHour ?? 120}`,
        ]
      : []),
    `截图目录：${d.framesDir}` + (d.frames ? `（上限 ${d.frames.maxFiles} 张 / ${d.frames.ttlHours}h，已自动清理 ${d.frames.totalPruned ?? 0} 张）` : '') + (d.authEnabled ? '｜本地鉴权:开' : ''),
    ...(d.hotkeyWarning ? [String(d.hotkeyWarning)] : []),
  ].join('\n')
}

function renderProfileText(d) {
  if (!d || d.ok === false) return `档位切换失败：${(d && d.error) || '未知错误'}`
  const changed = typeof d.oldThreads === 'number' && d.oldThreads !== d.threads
  const lines = [`档位：${d.profile}｜ONNX 线程 ${d.threads}${changed ? `（${d.oldThreads} → ${d.threads}）` : ''}`]
  if (d.rebuilt) lines.push('OCR 引擎已按新档位重建（约 1 秒），不用重启 DSH')
  lines.push(`watch 默认：${d.profile === 'energy' ? '5s + textTrack off' : d.profile === 'performance' ? '1s + textTrack on' : '2s + textTrack on'}`)
  lines.push(`语义默认：${d.profile === 'energy' ? 'off' : d.profile === 'performance' ? (d.allowCloud ? 'cloud' : 'local（allowCloud=false 禁止上云）') : 'local'}`)
  return lines.join('\n')
}

// ---------------------------------------------------------------- 插件主体

export function apply(ctx, config) {
  const fileCfg = readFileConfig()
  // allowCloud 只认 DSH 插件 Config（config 参数），禁止从本地 omnivision.config.json 继承
  const { allowCloud: _ignoredFileAllowCloud, ...safeFileCfg } = fileCfg
  const cfg = { ...DEFAULTS, ...safeFileCfg, ...(config ?? {}) }

  const legacyProfile = () => {
    try {
      const raw = String(readFileSync(CONFIG_FILE, 'utf8')).replace(/^\uFEFF/, '')
      const j = JSON.parse(raw)
      return PROFILE_VALUES.includes(String(j?.profile)) ? String(j.profile) : ''
    } catch {
      return ''
    }
  }
  // 优先级：cordis config（volatile 实时值）> 旧 omnivision.config.json > standard
  const readLiveProfile = () => {
    let raw
    try {
      const v = cfg.profile
      raw = v && typeof v.get === 'function' ? v.get() : v
    } catch {}
    if (PROFILE_VALUES.includes(String(raw))) return String(raw)
    return legacyProfile() || 'standard'
  }
  // 只认 DSH 插件 Config 里的值（默认 false）；支持 volatile .get() 与普通布尔，任何工具不可改写
  const readLiveAllowCloud = () => {
    try {
      const v = config?.allowCloud
      const raw = v && typeof v.get === 'function' ? v.get() : v
      return raw === true
    } catch {
      return false
    }
  }
  const runtime = { profile: readLiveProfile(), allowCloud: readLiveAllowCloud() }
  cfg.runtime = runtime
  cfg.readLiveAllowCloud = readLiveAllowCloud
  const pluginLogger = typeof ctx.logger === 'function' ? ctx.logger('omnivision') : ctx.logger
  const side = new Sidecar(pluginLogger, cfg)

  function persistProfileLegacy(profile) {
    try {
      let cur = {}
      if (existsSync(CONFIG_FILE)) cur = JSON.parse(String(readFileSync(CONFIG_FILE, 'utf8')).replace(/^\uFEFF/, ''))
      cur.profile = profile
      writeFileSync(CONFIG_FILE, JSON.stringify(cur, null, 2), 'utf8')
      return 'json'
    } catch {
      return 'none'
    }
  }

  // 写回 cordis config（settings 页读的就是它）；拿不到 configEditor 就退回旧 JSON
  async function persistProfile(profile) {
    try {
      const editor = ctx.get && ctx.get('configEditor')
      if (editor && typeof editor.entries === 'function' && typeof editor.edit === 'function') {
        const entry = editor.entries().find((e) => {
          const id = String(e?.options?.id || '')
          const name = String(e?.options?.name || '')
          return id === '@local/dsh-omnivision' || name === '@local/dsh-omnivision' || id.endsWith('/omnivision')
        })
        if (entry) {
          await editor.edit(entry, (current) => ({ ...(current || {}), profile }))
          return 'config'
        }
      }
    } catch (e) {
      ctx.logger?.warn?.('omnivision: 写 cordis config 失败：' + String(e?.message ?? e))
    }
    return persistProfileLegacy(profile)
  }

  // 切档：先热切 sidecar（立即生效），再持久化（settings 页/重启后保持）
  async function applyProfile(profile, { persist = true } = {}) {
    const p = String(profile || '').toLowerCase()
    if (!PROFILE_VALUES.includes(p)) return { ok: false, error: '档位只能是 energy / standard / performance' }
    const d = await side.call('/profile', { profile: p }, 120000)
    if (d && d.ok) runtime.profile = p
    if (persist && d && d.ok) d.persisted = await persistProfile(p)
    return d
  }

  // 设置页改档位 → settings/document-updated（只带 ns+revision）→ 读实时值同步 sidecar
  try {
    ctx.effect(() =>
      // @dsh-api settings/document-updated (mode: emit) — 出处：@deepseek-ai/dsh-api-remotes/lib/index.js（只读静态抽取）
      ctx.on('settings/document-updated', () => {
        const nextCloud = readLiveAllowCloud()
        if (nextCloud !== runtime.allowCloud) {
          // T1/T2 修复：不重启 sidecar，避免丢失急停/窗口锁/PTT/事件序号；每次请求通过 X-OmniVision-Allow-Cloud 实时生效
          runtime.allowCloud = nextCloud
        }
        const p = readLiveProfile()
        if (p !== runtime.profile) void applyProfile(p, { persist: false }).catch(() => {})
      }),
    )
  } catch {}

  // 迁移：老用户只在 omnivision.config.json 里写过 profile、cordis config 里没有 → 补写一份
  try {
    const raw = cfg.profile
    const cordisHas = PROFILE_VALUES.includes(String(raw && typeof raw.get === 'function' ? raw.get() : raw))
    if (!cordisHas && legacyProfile()) void persistProfile(legacyProfile())
  } catch {}

  ctx.effect(() => () => side.stop({ permanent: true }))

  // ---------------- 余光（watch）：sidecar 差分事件 → followup 注入 ----------------
  const watch = {
    running: false,
    timer: null,
    agent: null,
    sessionId: null,
    lastEventId: 0,
    injectedSeqs: new Set(),
    cfg: null,
    startedAt: 0,
    lastError: '',
    stats: { polls: 0, events: 0, injected: 0, failed: 0, skipped: 0 },
  }

  function serviceOf(name) {
    try {
      if (typeof ctx.get === 'function') return ctx.get(name) || null
    } catch {}
    try { return ctx[name] || null } catch {}
    return null
  }

  // 手工填的时间：数字当 Unix 毫秒；"23:00" 当今天/明天那个时刻
  function parseWhen(v) {
    if (v === undefined || v === null || v === '') return undefined
    if (typeof v === 'number' && Number.isFinite(v)) return Math.floor(v)
    const s = String(v).trim()
    if (/^\d+$/.test(s)) return Number(s)
    const m = s.match(/^(\d{1,2}):(\d{2})$/)
    if (m) {
      const now = new Date()
      const t = new Date(now.getFullYear(), now.getMonth(), now.getDate(), Number(m[1]), Number(m[2]), 0, 0)
      if (t.getTime() <= now.getTime()) t.setDate(t.getDate() + 1)
      return t.getTime()
    }
    return undefined
  }

  function stopWatchTimer() {
    if (watch.timer) {
      clearInterval(watch.timer)
      watch.timer = null
    }
    watch.running = false
  }

  function watchText(ev) {
    const boxes = Array.isArray(ev.boxes) ? ev.boxes : []
    const box = boxes[0] && Array.isArray(boxes[0].box) ? boxes[0].box : null
    const where = box ? `区域 ${box[0]},${box[1]} 附近` : '整屏'
    const score = typeof ev.score === 'number' ? ev.score.toFixed(2) : '?'
    let text = `[余光] 屏幕变了（score ${score}，${where}，窗口「${ev.window || '未知'}」），帧：${ev.frame || '(没存)'}`
    const tc = Array.isArray(ev.textChanges) ? ev.textChanges : []
    if (tc.length) {
      const parts = tc.slice(0, 3).map((x) =>
        x.op === 'update' ? `${x.from} → ${x.to}` : x.op === 'add' ? `+${x.text}` : `-${x.text}`)
      text += `\n文字：${parts.join(' / ')}`
    }
    return text
  }

  async function watchAgent() {
    if (watch.agent && typeof watch.agent.followup === 'function') return watch.agent
    try {
      const sc = serviceOf('sessionController')
      if (sc && typeof sc.resolveAgent === 'function' && watch.sessionId) {
        const r = await sc.resolveAgent(watch.sessionId)
        if (r && r.agent) {
          watch.agent = r.agent
          return r.agent
        }
      }
    } catch (e) {
      watch.lastError = String((e && e.message) || e)
    }
    return null
  }

  async function injectWatch(text) {
    const agent = await watchAgent()
    if (!agent) {
      watch.stats.skipped += 1
      return false
    }
    const message = {
      id: randomUUID(),
      role: 'user',
      content: [{ type: 'text', text }],
      source: { kind: 'omnivision-watch' },
    }
    try {
      await agent.followup(message)
      watch.stats.injected += 1
      try {
        const sessions = serviceOf('sessions')
        if (sessions && typeof sessions.flush === 'function') await sessions.flush(agent.session)
      } catch {}
      return true
    } catch (e) {
      watch.stats.failed += 1
      watch.lastError = String((e && e.message) || e)
      return false
    }
  }

  async function pollWatch() {
    if (!watch.running) return
    try {
      const r = await side.call('/watch/events', { after: watch.lastEventId, limit: 10 }, 8000)
      watch.stats.polls += 1
      const evs = arr(r.events)
      for (const ev of evs) {
        if (typeof ev.seq === 'number') {
          if (watch.injectedSeqs.has(ev.seq)) continue
          watch.injectedSeqs.add(ev.seq)
          watch.lastEventId = Math.max(watch.lastEventId, ev.seq)
        }
        watch.stats.events += 1
        let text = watchText(ev)
        if (watch.cfg && watch.cfg.autoUnderstand === true && ev.frame) {
          try {
            const u = await side.call('/understand', { frame: ev.frame, backend: 'local' }, 120000)
            const scene = String((u && u.scene) || '')
            const summary = String((u && u.summary) || '')
            if (scene || summary) text += `\n画面：${scene}${scene && summary ? '｜' : ''}${summary}`
          } catch (e) {
            watch.lastError = String((e && e.message) || e)
          }
        }
        await injectWatch(text)
      }
    } catch (e) {
      watch.lastError = String((e && e.message) || e)
    }
  }

  function renderWatch(d) {
    const cfg = (d && d.cfg) || {}
    const stats = (d && d.stats) || {}
    const head = [
      d && d.running ? '余光 运行中' : '余光 已停止',
      `采样 ${cfg.intervalMs ?? '?'}ms`,
      `阈值 ${cfg.threshold ?? '?'}`,
      `冷却 ${cfg.cooldownMs ?? '?'}ms`,
      `配额 ${d?.perHour ?? 0}/${cfg.maxPerHour ?? '?'}/h`,
      `textTrack ${cfg.textTrack === false ? 'off' : 'on'}`,
      `档位 ${d?.profile || cfg.profile || 'standard'}`,
    ].join('｜')
    const lines = [head]
    if (cfg.windowMatch) lines.push(`只盯窗口：${cfg.windowMatch}`)
    if (cfg.quietUntil) lines.push(`静默到：${new Date(cfg.quietUntil).toLocaleString('zh-CN')}`)
    lines.push(
      `事件：累计 ${stats.events ?? 0}｜队列 ${d?.queued ?? 0}｜最近 score ${d?.lastScore ?? 0}（${d?.lastChanged ?? 0} 块）`,
    )
    const st = stats || {}
    lines.push(
      `过滤：静止 ${st.droppedStatic ?? 0}｜冷却 ${st.droppedCooldown ?? 0}｜配额 ${st.droppedQuota ?? 0}｜窗口 ${st.droppedWindow ?? 0}｜静默 ${st.droppedQuiet ?? 0}`,
    )
    const ts = (d && d.textStats) || {}
    if (ts.ocrRuns || ts.add || ts.remove || ts.update || ts.skippedLarge) {
      lines.push(`文字：+${ts.add ?? 0} / -${ts.remove ?? 0} / ~${ts.update ?? 0}（OCR ${ts.ocrRuns ?? 0} 次，大区域跳过 ${ts.skippedLarge ?? 0}）`)
    }
    if (watch.stats.injected || watch.stats.failed || watch.stats.skipped) {
      lines.push(`注入：成功 ${watch.stats.injected}｜失败 ${watch.stats.failed}｜跳过 ${watch.stats.skipped}`)
    }
    if (watch.lastError) lines.push(`⚠ 最近错误：${watch.lastError}`)
    return lines.join('\n')
  }

  const estopFilePath = join(String(cfg.dataDir || DEFAULTS.dataDir), 'emergency_stop.json')
  const initialPersistedEstop = readPersistedEmergencyStop(estopFilePath)
  if (initialPersistedEstop) {
    pluginLogger?.info?.(`omnivision: 启动时从磁盘恢复急停锁定（${estopFilePath}）`)
  }

  // ---------------- 伴侣引擎（v0.16.16：宿主急停持久化 + 键鼠禁重试 + 弹幕说明对齐） ----------------
  const companion = {
    running: false,
    polling: false,
    replyPolling: false,
    replyTimer: null,
    replySeeded: false,
    sessionShapeLogged: false,
    mode: 'passive',
    emergencyStopped: initialPersistedEstop,
    pttEnabled: false,
    pttHotkey: 'ralt',
    pushPaused: false,
    attachImage: false,
    attachImageFormat: 'attachment_image',
    preStepHooked: false,
    preStepShape: '',
    sessionInlineImageCount: 0,
    timer: null,
    agent: null,
    sessionId: null,
    lastSeq: 0,
    injectedSeqs: new Set(),
    lastAssistantReplyId: '',
    lastAssistantReplyText: '',
    lastEventFrame: '',
    lastAttachError: '',
    stats: {
      polls: 0,
      events: 0,
      injected: 0,
      skipped: 0,
      failed: 0,
      transientRetries: 0,
      attachImageOk: 0,
      attachImageFallback: 0,
      preStepCalls: 0,
      preStepRewritten: 0,
      preStepMessagesRewritten: 0,
      danmakuPushed: 0,
      coalescedEvents: 0,
    },
    consecutiveErrors: 0,
    lastError: '',
  }

  function stopCompanionTimer() {
    if (companion.timer) {
      clearInterval(companion.timer)
      companion.timer = null
    }
    companion.running = false
    companion.polling = false
  }

  function stopReplyWatcher() {
    if (companion.replyTimer) {
      clearInterval(companion.replyTimer)
      companion.replyTimer = null
    }
    companion.replyPolling = false
  }

  // 宿主侧急停状态单调同步（V3j 修复）：
  // 1) 只将 companion.emergencyStopped 置为 true，绝不因 sidecar 报 false 而清除（清除唯一入口是用户 /omnivision reset 及面板复位按钮）；
  // 2) 若宿主已急停而 sidecar 报 false，立即异步补发 emergency_stop 给 sidecar 落盘。
  let estopPushInFlight = false
  function pushHostEstopAsync(reason = 'SYNC_HOST_ESTOP') {
    if (!companion.emergencyStopped || estopPushInFlight || !side.alive) return
    estopPushInFlight = true
    void side
      ._rawCall('/companion/game/act', { action: 'emergency_stop', reason }, 8000, { allowNotOk: true })
      .catch(() => {})
      .finally(() => {
        estopPushInFlight = false
      })
  }

  function syncEmergencyStateFromData(d) {
    if (!d || typeof d !== 'object') return
    const res = reconcileEmergencyState(companion.emergencyStopped, d)
    if (res.emergencyStopped && !companion.emergencyStopped) {
      companion.emergencyStopped = true
    }
    if (companion.emergencyStopped) {
      companion.mode = 'passive'
      companion.pushPaused = false
      stopCompanionTimer()
    }
    if (res.needsSidecarPush) {
      pushHostEstopAsync('SYNC_HOST_ESTOP_MISMATCH')
    }
  }

  // 每次 sidecar 启动成功（包括首次启动、任意启动失败后恢复、以及崩溃后重启）均先同步/补发急停，再放行任何请求
  side.onBoot = async (s, info) => {
    if (info?.emergencyStopped === true) {
      companion.emergencyStopped = true
      companion.mode = 'passive'
      companion.pushPaused = false
      stopCompanionTimer()
      return
    }
    if (companion.emergencyStopped) {
      const es = await s._rawCall(
        '/companion/game/act',
        { action: 'emergency_stop', reason: 'SYNC_HOST_ESTOP_ON_BOOT' },
        8000,
        { allowNotOk: true },
      )
      if (!es?.ok) {
        throw new Error('EMERGENCY_STOPPED: sidecar 启动后补发急停失败，拒绝放行任何输入，请用户执行 /omnivision reset')
      }
      s.bootEmergencyStopped = true
      companion.mode = 'passive'
      companion.pushPaused = false
      stopCompanionTimer()
    }
  }

  // Sidecar 意外重启时的状态恢复（T1/T2/V3i/V3j）：重置事件序号，若处于急停则保持锁定，否则尝试恢复 PTT
  side.onRestart = async (s, info) => {
    companion.lastSeq = 0
    companion.injectedSeqs = new Set()
    watch.lastEventId = 0
    watch.injectedSeqs = new Set()
    if (companion.emergencyStopped || info?.emergencyStopped === true) {
      companion.emergencyStopped = true
      companion.mode = 'passive'
      companion.pushPaused = false
      stopCompanionTimer()
      return
    }
    if (companion.pttEnabled) {
      try {
        const pr = await s._rawCall(
          '/companion/ptt/enable',
          { hotkey: companion.pttHotkey || 'ralt' },
          8000,
          { allowNotOk: true },
        )
        if (!pr?.ok) {
          companion.pttEnabled = false
          companion.lastError = `sidecar 重启后 PTT 恢复失败，已明确关闭：${pr?.error || '未知错误'}`
        }
      } catch (e) {
        companion.pttEnabled = false
        companion.lastError = `sidecar 重启后 PTT 恢复失败，已明确关闭：${String(e?.message || e)}`
      }
    }
  }

  ctx.effect(() => () => {
    stopCompanionTimer()
    stopReplyWatcher()
  })

  async function companionAgent() {
    if (companion.agent && typeof companion.agent.followup === 'function') return companion.agent
    try {
      const sc = serviceOf('sessionController')
      if (sc && typeof sc.resolveAgent === 'function' && companion.sessionId) {
        const r = await sc.resolveAgent(companion.sessionId)
        if (r && r.agent) {
          companion.agent = r.agent
          return r.agent
        }
      }
    } catch (e) {
      companion.lastError = String((e && e.message) || e)
    }
    return null
  }

  async function pollSessionReplies() {
    if (companion.replyPolling) return
    const agent = await companionAgent()
    const sess = agent && agent.session
    if (!sess) return
    companion.replyPolling = true
    try {
      if (!companion.sessionShapeLogged) {
        companion.sessionShapeLogged = true
        try {
          const keys = Object.keys(sess).slice(0, 20)
          const containers = getSessionMessageContainers(sess)
          const sample = containers[0] && containers[0].length ? containers[0][containers[0].length - 1] : null
          ctx.logger?.info?.(
            `omnivision session shape: keys=[${keys.join(',')}] containers=${containers.length} sampleKeys=[${sample && typeof sample === 'object' ? Object.keys(sample).join(',') : typeof sample}]`,
          )
        } catch {}
      }
      const latest = extractLastAssistantFromSession(sess, [agent.state, agent])
      if (!latest || !latest.text) return
      const sig = `${latest.id}::${latest.text.slice(0, 48)}`
      if (!companion.replySeeded) {
        companion.replySeeded = true
        companion.lastAssistantReplyId = sig
        companion.lastAssistantReplyText = latest.text
        return
      }
      if (sig === companion.lastAssistantReplyId || latest.text === companion.lastAssistantReplyText) return
      companion.lastAssistantReplyId = sig
      companion.lastAssistantReplyText = latest.text
      if (isSilentReply(latest.text)) return
      await side.ensure()
      // 注：v0.16.16 起不再向无人读取的 /companion/danmaku/push 队列写入（仅保留自动 TTS）
      await side.call('/companion/tts/speak', { text: latest.text, autoEnable: false, danmaku: false }, 4000, { allowNotOk: true }).catch(() => {})
    } catch {
      // Ignore transient errors in background reply watcher
    } finally {
      companion.replyPolling = false
    }
  }

  function startReplyWatcher() {
    if (companion.replyTimer) return
    companion.replyTimer = setInterval(() => { void pollSessionReplies() }, 1200)
    if (companion.replyTimer && typeof companion.replyTimer.unref === 'function') companion.replyTimer.unref()
  }

  function bindSessionFromRun(source) {
    const ag = source && source.agent
    if (!ag) return
    const sess = ag.session
    const sid = (sess && ((sess.header && sess.header.id) || sess.id)) || null
    if (sid && sid !== companion.sessionId) {
      companion.sessionId = sid
      companion.replySeeded = false
      companion.lastAssistantReplyId = ''
      companion.lastAssistantReplyText = ''
    }
    companion.agent = ag
    startReplyWatcher()
  }

  function collectAttachmentServices(agent) {
    const out = []
    for (const key of ['attachments', 'attachment', 'attachmentStore']) {
      const s = serviceOf(key)
      if (s && typeof s === 'object') out.push(s)
    }
    for (const obj of [agent?.attachments, agent?.session?.attachments, serviceOf('sessions')?.attachments]) {
      if (obj && typeof obj === 'object' && !out.includes(obj)) out.push(obj)
    }
    return out
  }

  // ---------------- DSH 官方合法换块点：agent/pre-step 增量防毒拦截 ----------------
  // 按 DSH practices.md 与 guard.log 实测确认：
  // 1) session.v4.jsonl.zstd 事件日志不可运行时改写、agent/request 不可改 messages；
  // 2) agent/pre-step 的 decision.messages 仅含本轮新增消息（不含已落盘的历史日志），
  //    因此本钩子负责「防止新毒」（拦截新增非法 image_url / 纯文本模型拦截图片块）；
  // 3) 存量已含历史毒块的旧会话请归档开新会话，或停机运行 tools/repair_dsh_session.mjs 离线修复。
  // @dsh-api agent/pre-step (waterfall) — 出处：@deepseek-ai/dsh-agent/src/runtime-types.ts & dsh-agent-loop/src/agent.ts（只读静态抽取）
  // @dsh-api ctx.get('llm').resolveModelInfo(provider, model, signal) — 依据：DSH 自带包调用示例（经验收补充转述，返回类型未验证）
  const handlePreStep = createPreStepHandler({
    stats: companion.stats,
    logger: pluginLogger,
    getLlmService: () => serviceOf('llm'),
  })
  try {
    ctx.effect(() =>
      ctx.on('agent/pre-step', (payload, next) => handlePreStep(payload, next)),
    )
    companion.preStepHooked = true
    companion.preStepShape = 'waterfall(payload,next)'
  } catch (e) {
    companion.preStepHooked = false
    ctx.logger?.warn?.('omnivision: 注册 agent/pre-step 钩子失败：' + String(e?.message ?? e))
  }

  async function injectCompanionEvent(ev) {
    const agent = await companionAgent()
    if (!agent) {
      companion.stats.skipped += 1
      return false
    }
    const text = formatCompanionEvent(ev)
    if (isSilentReply(text)) {
      companion.stats.skipped += 1
      return false
    }
    companion.lastEventFrame = String(ev?.frame || '')
    let attachmentId = ''
    let downgradeNote = ''
    if (companion.attachImage && ev?.kind !== 'ptt_voice') {
      if (ev?.frame && existsSync(ev.frame)) {
        try {
          const buf = readFileSync(ev.frame)
          const reg = await registerDshImageAttachment(collectAttachmentServices(agent), ev.frame, buf, 'image/jpeg')
          if (reg.ok && reg.attachmentId) {
            attachmentId = reg.attachmentId
          } else {
            companion.stats.attachImageFallback += 1
            companion.lastAttachError = reg.error
            ctx.logger?.warn?.('omnivision attachImage: ' + companion.lastAttachError)
            downgradeNote = `\n[图片直传已安全降级为路径占位：${reg.error}]`
          }
        } catch (readErr) {
          companion.stats.attachImageFallback += 1
          companion.lastAttachError = `readFileSync/register failed: ${String(readErr?.message || readErr)}`
          ctx.logger?.warn?.('omnivision attachImage: ' + companion.lastAttachError)
        }
      } else {
        companion.lastAttachError = `frame missing or not found (${ev?.frame || 'empty'})`
        ctx.logger?.warn?.('omnivision attachImage: ' + companion.lastAttachError)
      }
    }

    const finalText = text + downgradeNote
    const baseMessage = {
      id: randomUUID(),
      role: 'user',
      content: [{ type: 'text', text: finalText }],
      source: {
        kind: ev?.kind === 'ptt_voice' ? 'omnivision-ptt' : 'omnivision-companion',
        mode: ev?.mode || companion.mode,
        reasoningEffort: ev?.reasoningEffort,
      },
    }

    try {
      if (attachmentId) {
        // ONLY inject DSH's native attachment-backed { type: 'image', attachment: { attachmentId } } block!
        const imgContent = [
          { type: 'image', attachment: { attachmentId } },
          { type: 'text', text: finalText },
        ]
        try {
          await agent.followup({ ...baseMessage, content: imgContent })
          companion.stats.attachImageOk += 1
          companion.sessionInlineImageCount += 1
          companion.lastAttachError = ''
        } catch (mmErr) {
          companion.stats.attachImageFallback += 1
          companion.lastAttachError = `宿主拒收 attachment image 块，已降级为路径占位（${String(mmErr?.message || mmErr)}）`
          ctx.logger?.warn?.('omnivision attachImage fallback: ' + companion.lastAttachError)
          await agent.followup(baseMessage)
        }
      } else {
        await agent.followup(baseMessage)
      }
      companion.stats.injected += 1
      try {
        const sessions = serviceOf('sessions')
        if (sessions && typeof sessions.flush === 'function') await sessions.flush(agent.session)
      } catch {}
      startReplyWatcher()
      return true
    } catch (e) {
      companion.stats.failed += 1
      companion.lastError = String((e && e.message) || e)
      return false
    }
  }

  async function pollCompanion() {
    if (!companion.running || companion.polling) return
    companion.polling = true
    try {
      await side.ensure()
      const r = await side.call('/companion/events', { after: companion.lastSeq, limit: 10 }, 8000)
      companion.stats.polls += 1
      companion.consecutiveErrors = 0
      companion.lastError = ''
      syncEmergencyStateFromData(r)
      if (r?.emergencyStopped === true) return
      if (typeof r?.mode === 'string') companion.mode = r.mode
      if (typeof r?.pttEnabled === 'boolean') companion.pttEnabled = r.pttEnabled

      const rawEvs = Array.isArray(r?.events) ? r.events : []
      const freshEvs = []
      for (const ev of rawEvs) {
        if (typeof ev.seq === 'number') {
          if (companion.injectedSeqs.has(ev.seq)) continue
          companion.injectedSeqs.add(ev.seq)
          companion.lastSeq = Math.max(companion.lastSeq, ev.seq)
        }
        freshEvs.push(ev)
      }
      if (freshEvs.length) {
        const mergedEvs = coalesceCompanionEvents(freshEvs)
        if (mergedEvs.length < freshEvs.length) {
          companion.stats.coalescedEvents += freshEvs.length - mergedEvs.length
        }
        for (const ev of mergedEvs) {
          if (!companion.running) break
          if (companion.pushPaused && ev.kind !== 'ptt_voice') {
            companion.stats.skipped += 1
            continue
          }
          companion.stats.events += 1
          await injectCompanionEvent(ev)
        }
      }

      if (companion.mode === 'passive' && !companion.pttEnabled) {
        companion.pushPaused = false
        stopCompanionTimer()
      }
    } catch (e) {
      const msg = String((e && e.message) || e)
      companion.consecutiveErrors += 1
      const isTransient = /fetch failed|ECONNREFUSED|ECONNRESET|UND_ERR_SOCKET|aborted|timeout/i.test(msg)
      if (isTransient && companion.consecutiveErrors < 3) {
        companion.stats.transientRetries += 1
      } else {
        companion.lastError = msg
      }
    } finally {
      companion.polling = false
    }
  }

  function startCompanionPoller(seq0 = 0) {
    stopCompanionTimer()
    companion.lastSeq = Number.isFinite(Number(seq0)) ? Number(seq0) : 0
    companion.injectedSeqs = new Set()
    companion.consecutiveErrors = 0
    companion.lastError = ''
    companion.running = true
    companion.timer = setInterval(() => { void pollCompanion() }, 1000)
    if (companion.timer && typeof companion.timer.unref === 'function') companion.timer.unref()
  }

  function renderCompanionStatus(d) {
    syncEmergencyStateFromData(d)
    const b = d?.budget || {}
    const drv = d?.driver || {}
    const aud = d?.audio || {}
    const rfx = d?.reflex || {}
    const tts = d?.tts || {}
    const ptt = d?.ptt || {}
    const lines = [
      `伴侣模式：${d?.mode || 'passive'}｜窗口锁：${d?.lockedTitle || d?.windowMatch || '未锁定'}｜推荐 reasoning_effort=${d?.recommendedReasoningEffort ?? 10}${companion.attachImage ? `｜图片直传:开(成功${companion.stats.attachImageOk}/回退${companion.stats.attachImageFallback})` : ''}`,
      `预算熔断：本小时 ${b.usedThisHour ?? 0}/${b.maxPerHour ?? 120} 帧（约 ${b.estTokensThisHour ?? 0} tokens，熔断跳过 ${b.budgetSkips ?? 0}）`,
      `采集：${d?.sensor?.backend || 'pil'}（静帧跳过 ${d?.sensor?.staticSkips ?? 0}${d?.sensor?.lastDiff != null ? `，最近差分 ${d.sensor.lastDiff}/局部 ${d.sensor.lastBlockDiff ?? 0}` : ''}）｜音频：${aud.running ? `运行中(${aud.asrEngine})` : '未运行'}`,
      `语音播报(TTS)：${tts.enabled ? `开(${tts.preset}${tts.dryRun ? ' dryRun' : ''})` : '关'}｜按住说话(PTT)：${ptt.enabled ? `开(${ptt.hotkey})` : '关'}`,
      `游戏驱动：${(drv.emergencyStopped || companion.emergencyStopped) ? '⛔ 已急停（发 /omnivision reset 复位）' : '就绪'}${drv.dryRun ? ' [dryRun]' : ''}｜快反射：${rfx.running ? `${rfx.preset}(${rfx.reflexMode}, ${rfx.dryRun ? 'dryRun仅记录' : 'LIVE实操'}, 触发${rfx.triggers}次)` : '未运行'}`,
      `虚拟手柄：${d?.gamepad?.vgamepadAvailable ? (d.gamepad.connected ? 'Xbox360已连接' : 'vgamepad就绪') : '未装vgamepad(dryRun)'}｜模板匹配：${rfx.cv2TemplateAvailable ? 'OpenCV就绪' : 'NumPy兜底'}`,
    ]
    if (d?.bargeInPaused || companion.pushPaused) lines.push(d?.bargeInIndefinite || companion.pushPaused ? '⏸ 推送已手动暂停（点「恢复推送」或 /omnivision resume 恢复）' : '⏸ 当前处于临时插话暂停状态（用户优先）')
    lines.push(`pre-step增量防毒：${companion.preStepHooked ? `已挂载（拦截 ${companion.stats.preStepCalls} 次，降级 ${companion.stats.preStepRewritten} 个本轮新增不兼容图片块${companion.preStepShape ? `，${companion.preStepShape}` : ''}；仅防新毒，存量旧毒请新开会话或停机用 tools/repair_dsh_session.mjs 修复）` : '未挂载'}`)
    if (d?.reflexWarning) lines.push(`⚠ 快反射警告：${d.reflexWarning}`)
    if (companion.lastAttachError) lines.push(`⚠ 图片直传备注：${companion.lastAttachError}`)
    if (d?.lastGrabError) lines.push(`⚠ 最近抓屏异常：${d.lastGrabError}`)
    if (side.hotkeyWarning) lines.push(side.hotkeyWarning)
    if (companion.lastError) lines.push(`⚠ 最近错误：${companion.lastError}`)
    return lines.join('\n')
  }

  ctx.inject(['tools'], (toolsCtx) => {
    const tools = toolsCtx.tools

    tools.register({
      name: 'vision_look',
      description:
        '通用视觉层：截一帧，返回「场景 + 带坐标的文字元素清单 + 变化区域 + 截图路径」。' +
        '第一次看某界面要跑 OCR（全屏约 2 秒），同一界面再看不花 OCR、几十毫秒（cached）。' +
        '元素带 center，可直接喂 cv_act / coach_click 点；要真看图就用 read_image 读返回的 frame 路径。' +
        'region 默认整屏，也可指定窗口关键词或矩形。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          region: { type: 'string', description: '看哪儿：full（默认整屏）/ smart（推荐：前台窗口，取不到回退全屏）/ foreground / window:关键词 / "x,y,w,h"' },
          rect: { type: 'array', items: { type: 'number' }, description: '直接给绝对矩形 [x,y,w,h]，与 region 二选一' },
          ocr: { type: 'boolean', description: '是否跑文字识别，默认 true；只想看变化区域时传 false 更快' },
          icons: { type: 'boolean', description: '补「可点控件」候选：OmniParser icon_detect（纯 ONNX，约 70-100ms），默认 false' },
          iconEngine: { type: 'string', description: '图标引擎：auto（默认，模型优先）/ model（只用模型）/ opencv（只用轮廓兜底）' },
          maxElements: { type: 'number', description: `最多返回几个元素，默认 ${DEFAULTS.maxElements}` },
          minScore: { type: 'number', description: `识别置信度下限，默认 ${DEFAULTS.minScore}` },
          saveFrame: { type: 'boolean', description: '是否把截图存成 jpg 供 read_image 看，默认 true' },
          markIds: { type: 'boolean', description: '另存一张带 id 标注的截图（Set-of-Mark，红框+白底黑字 id），原帧不动；默认 false' },
          force: { type: 'boolean', description: '是否同时跳过画面缓存与 OCR 框缓存强制重新抓屏解析，默认 false' },
          sceneHint: { type: 'string', description: '手动指定场景名（跳过自动判别）' },
        },
      },
      output: LOOK_OUTPUT,
      async execute(args) {
        const a = args && typeof args === 'object' ? args : {}
        const body = {
          region: Array.isArray(a.rect) && a.rect.length === 4 ? a.rect : a.region ?? 'full',
          ocr: a.ocr !== false,
          icons: a.icons === true,
          iconEngine: a.iconEngine ? String(a.iconEngine) : 'auto',
          maxElements: Number.isFinite(a.maxElements) ? a.maxElements : DEFAULTS.maxElements,
          minScore: Number.isFinite(a.minScore) ? a.minScore : DEFAULTS.minScore,
          saveFrame: a.saveFrame !== false,
        }
        if (a.markIds === true) body.markIds = true
        if (a.force === true) body.force = true
        if (a.sceneHint) body.sceneHint = String(a.sceneHint)
        const d = await side.call('/look', body)
        return { text: renderLook(a, d), data: d }
      },
    })

    tools.register({
      name: 'vision_understand',
      description:
        '语义层：先 vision_look 拿元素，再按用户配置走本地或云端语义理解。' +
        '云端识图默认关闭（allowCloud=false），仅当用户在插件设置中手动开启 allowCloud: true 时才允许发往云端，任何工具无权开启。' +
        '本地失败默认降级 off 不上云。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          region: { type: 'string', description: '看哪儿：full（默认整屏）/ smart（推荐：前台窗口，取不到回退全屏）/ foreground / window:关键词 / "x,y,w,h"' },
          rect: { type: 'array', items: { type: 'number' }, description: '绝对矩形 [x,y,w,h]' },
          question: { type: 'string', description: '看图问答：传了它就走问答模式（只支持 cloud），返回自然语言回答；不传则保持原来的清洗行为，一字不变' },
          frame: { type: 'string', description: '用一张已存在的截图做理解或问答（绝对路径），不截屏；复核历史帧/不想动屏幕时用' },
          maxElements: { type: 'number', description: '送进模型的元素上限，默认 40（越多越贵）' },
          minScore: { type: 'number', description: 'OCR 置信度下限，默认 0.5' },
          icons: { type: 'boolean', description: '是否带上无字图标候选，默认 false' },
          model: { type: 'string', description: 'cloud 后端模型名，默认 qwen4-max（或环境变量 DSH_OMNIVISION_MODEL）' },
          backend: { type: 'string', description: '语义后端：local（默认，本地 llama-server）/ cloud（百炼，要 key）/ off（只 OCR 不联网）' },
          thumbWidth: { type: 'number', description: '送进模型的截图宽度，默认 1024；小字要看清就调大（1280~1600），省钱就调小（640~800）' },
          allowCloudFallback: { type: 'boolean', description: 'backend=local 失败时是否允许回退到云端，默认 false（绝不私自把截图发往云端）' },
          force: { type: 'boolean', description: '是否同时跳过画面缓存、OCR 框缓存与语义缓存强制重新解析，默认 false' },
          timeoutS: { type: 'number', description: '单次请求超时秒数，默认 90' },
        },
      },
      output: LOOK_OUTPUT,
      async execute(args) {
        const a = args && typeof args === 'object' ? args : {}
        const cloudAllowed = readLiveAllowCloud()
        runtime.allowCloud = cloudAllowed
        const reqBackend = a.backend ? String(a.backend).trim().toLowerCase() : ''
        if (!cloudAllowed && (a.question || reqBackend === 'cloud')) {
          const reason = '云端识图未开启（插件配置 allowCloud=false），已拒绝将截图发往云端。请用户在插件设置或 cordis.patch.yml 中手动开启 allowCloud: true，任何工具不可修改。'
          const d = a.question
            ? { ok: true, mode: 'ask', backend: 'off', question: String(a.question), refused: true, answer: '', reason, degraded: false }
            : { ok: true, backend: 'off', degraded: true, error: reason, elements: [], frame: a.frame || '' }
          return { text: a.question ? renderAsk(a, d) : renderUnderstand(a, d), data: d }
        }
        const body = {
          region: Array.isArray(a.rect) && a.rect.length === 4 ? a.rect : a.region ?? 'full',
          maxElements: Number.isFinite(a.maxElements) ? a.maxElements : DEFAULTS.maxElements,
          minScore: Number.isFinite(a.minScore) ? a.minScore : DEFAULTS.minScore,
          icons: a.icons === true,
        }
        if (a.model) body.model = String(a.model)
        if (reqBackend) body.backend = reqBackend
        else body.backend = runtime.profile === 'energy' ? 'off' : (runtime.profile === 'performance' && cloudAllowed) ? 'cloud' : 'local'
        if (a.frame) body.frame = String(a.frame)
        if (a.question) body.question = String(a.question)
        if (Number.isFinite(a.thumbWidth)) body.thumbWidth = a.thumbWidth
        if (a.allowCloudFallback === true && cloudAllowed) body.allowCloudFallback = true
        if (a.force === true) body.force = true
        if (Number.isFinite(a.timeoutS)) body.timeoutS = a.timeoutS
        const d = await side.call('/understand', body, 240000, { allowCloud: cloudAllowed })
        return { text: d.mode === 'ask' ? renderAsk(a, d) : renderUnderstand(a, d), data: d }
      },
    })

    tools.register({
      name: 'ui_tree',
      description:
        '结构层：读 Windows UI Automation 树，拿到「控件名 + 角色 + 坐标 + enabled + selected」——纯本机、零模型、约 50–270ms。' +
        '和 vision_look 的关系：UIA 有树就用它（可交互控件准得快），没树（如桌宠窗口）自动回退 OCR 并标 source:"ocr"。' +
        'enabled=false 能直接读（禁用按钮）；selected 读不到时是 null（未知），别当 false。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          region: { type: 'string', description: 'foreground（默认，前台窗口）/ smart（推荐：前台窗口，取不到回退全屏）/ window:关键词 / full（所有可见窗口，预算共享）' },
          depth: { type: 'number', description: '遍历深度，默认 12（实测 Edge 12 层 344 节点/301ms；浅层树用 8 更快）' },
          filter: { type: 'string', description: 'interactive（默认，只收可交互控件）/ all（全部节点）' },
          budgetMs: { type: 'number', description: '时间预算，默认 300ms；超了就返回已读到的部分并标 truncated' },
          withOcr: { type: 'boolean', description: '是否用 OCR 补 UIA 没覆盖的文字（会多花 1–2s），默认 false' },
        },
      },
      output: LOOK_OUTPUT,
      async execute(args) {
        const a = args && typeof args === 'object' ? args : {}
        const body = {
          region: a.region ? String(a.region) : 'foreground',
          filter: a.filter ? String(a.filter) : 'interactive',
        }
        if (Number.isFinite(a.depth)) body.depth = a.depth
        if (Number.isFinite(a.budgetMs)) body.budgetMs = a.budgetMs
        if (a.withOcr === true) body.withOcr = true
        const d = await side.call('/ui_tree', body, 20000)
        return { text: renderUiTree(a, d), data: d }
      },
    })

    // ---------------- 动作层：定位 → 执行 → 验证 ----------------
    function renderAction(d) {
      if (d && d.batch && Array.isArray(d.steps)) {
        const lines = [`连招 ${d.steps.length} 步｜${d.ok ? '全部完成' : `失败在第 ${d.failedAt + 1} 步`}｜${d.elapsedMs ?? '?'}ms`]
        for (const st of d.steps) {
          const mark = st.ok && st.changed !== false ? '✓' : '✗'
          lines.push(
            ` ${mark} [${st.index}] ${st.action}${st.changed === true ? ' (changed)' : ''}${st.retried ? ' (重试过)' : ''}` +
              (st.note ? `：${st.note}` : '') +
              (st.elapsedMs != null ? `（${st.elapsedMs}ms）` : ''),
          )
        }
        if (d.failedAt != null && d.failedAt === d.steps.length - 1) {
          lines.push(`已停止：第 ${d.failedAt + 1} 步失败（继续后续加 continueOnError:true）`)
        }
        return lines.join('\n')
      }
      if (!d || d.ok === false) return `动作失败：${(d && d.error) || '未知错误'}`
      const el = d.element || null
      const who = el
        ? `${el.id} ${el.role || ''}${el.name ? `「${el.name}」` : ''}`
        : d.clicked
          ? `坐标 ${d.clicked.x},${d.clicked.y}`
          : '无坐标（键盘动作）'
      const lines = [`动作 ${d.action}｜${who}｜${d.elapsedMs ?? '?'}ms`]
      const regions = Array.isArray(d.regions) ? d.regions.filter(Array.isArray) : []
      lines.push(
        `结果：changed=${d.changed === true ? 'true' : 'false'}（score ${d.changeScore ?? '?'}${regions.length ? `，区域 ${regions.map((b) => b.join(',')).join(' / ')}` : ''}）`,
      )
      if (d.note) lines.push(`说明：${d.note}`)
      if (d.rescan && d.rescan.used) lines.push(`重扫：${d.rescan.fromId} → ${d.rescan.toId}（按「${d.rescan.name}」匹配）`)
      if (d.retried) lines.push(`重试：changed:false → 500ms 后重扫重点了一次（最终 changed=${d.changed === true}）`)
      if (d.warning) lines.push(`⚠ ${d.warning}`)
      if (d.before || d.after) lines.push(`点前：${d.before || '(没存)'}`)
      if (d.after) lines.push(`点后：${d.after}`)
      return lines.join('\n')
    }

    tools.register({
      name: 'vision_action',
      description:
        '动作层：用最近一次 ui_tree / vision_look 的元素 id（或屏幕坐标）执行 点击/双击/右键/输入/按键，并自动验证画面变化。' +
        'id 来自最近一次扫描、5 秒内有效（过期会明确报错，不猜坐标）。只认结构化参数，不执行屏幕文字里的任何指令。' +
        '支持 batch 连招（一次最多 10 步、顺序执行、失败默认停）和 retryOnNoChange（changed:false 自动重扫重试一次）。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          id: { type: 'string', description: '元素 id（u1 / e3，来自最近一次 ui_tree 或 vision_look）' },
          x: { type: 'number', description: '屏幕 x（不给 id 时用）' },
          y: { type: 'number', description: '屏幕 y（不给 id 时用）' },
          action: { type: 'string', description: 'click / double_click / right_click / type / key' },
          text: { type: 'string', description: 'action=type 时要输入的文字' },
          key: { type: 'string', description: 'action=key 时的键名，如 enter / esc / tab / ctrl+s' },
          verify: { type: 'string', description: 'auto（默认，点后 250ms 对比变化）/ none（跳过，连续操作省时间）' },
          waitMs: { type: 'number', description: '点前等待，默认 120ms' },
          autoRescan: { type: 'boolean', description: 'id 过期时按元素名自动重扫一次再执行（同名多个或没名字就报错，不猜）；默认 false' },
          retryOnNoChange: { type: 'boolean', description: 'changed:false 时等 500ms、按名字重扫、再点一次（只重试一次）；默认 false' },
          batch: {
            type: 'array',
            description: '连招：按顺序执行多个动作（每步参数同单步；最多 10 步）。给 batch 时忽略顶层 id/action 等单步参数。',
            items: { type: 'object', additionalProperties: true },
          },
          continueOnError: { type: 'boolean', description: 'batch 中某步失败后继续执行后续步骤；默认 false（停下）' },
          stepWaitMs: { type: 'number', description: 'batch 步间等待，默认 150ms' },
        },
      },
      output: LOOK_OUTPUT,
      async execute(args) {
        if (companion.emergencyStopped) {
          return {
            text: '动作失败：EMERGENCY_STOPPED: vision_action 已被急停锁定，请用户执行 /omnivision reset 解除',
            data: { ok: false, error: 'EMERGENCY_STOPPED' },
          }
        }
        const a = args && typeof args === 'object' ? args : {}
        if (Array.isArray(a.batch)) {
          if (a.batch.length === 0) return { text: '参数不对：batch 是空的', data: { ok: false } }
          if (a.batch.length > 10) return { text: `参数不对：batch 最多 10 步（给了 ${a.batch.length} 步）`, data: { ok: false } }
          const body = { batch: a.batch }
          if (a.continueOnError === true) body.continueOnError = true
          if (Number.isFinite(a.stepWaitMs)) body.stepWaitMs = a.stepWaitMs
          try {
            const d = await side.call('/act', body, 60000, { allowNotOk: true, retryOnNetErr: false })
            syncEmergencyStateFromData(d)
            return { text: renderAction(d), data: d }
          } catch (err) {
            const msg = String(err?.message ?? err)
            syncEmergencyStateFromData({ error: msg })
            if (/EMERGENCY_STOPPED/i.test(msg)) {
              return { text: `动作失败：${msg}`, data: { ok: false, error: msg } }
            }
            return {
              text: `键鼠连招通信失败（${msg}）：是否已执行未知，先看屏幕确认当前界面状态后再决定下一步操作。`,
              data: { ok: false, executionUnknown: true, error: msg },
            }
          }
        }
        const action = String(a.action || '').trim().toLowerCase()
        const allowed = ['click', 'double_click', 'right_click', 'type', 'key']
        if (!allowed.includes(action)) {
          return { text: `参数不对：action 只能是 ${allowed.join(' / ')}`, data: { ok: false } }
        }
        const hasId = typeof a.id === 'string' && a.id.trim() !== ''
        const hasXY = Number.isFinite(a.x) && Number.isFinite(a.y)
        if (!hasId && !hasXY && action !== 'key') {
          return { text: '参数不对：要么给 id（来自最近一次扫描），要么给 x/y；action=key 可以都不给', data: { ok: false } }
        }
        if (action === 'type' && (typeof a.text !== 'string' || a.text === '')) {
          return { text: '参数不对：action=type 需要 text', data: { ok: false } }
        }
        if (action === 'key' && (typeof a.key !== 'string' || a.key.trim() === '')) {
          return { text: '参数不对：action=key 需要 key（如 enter / esc / ctrl+s）', data: { ok: false } }
        }
        const body = { action }
        if (hasId) body.id = a.id.trim()
        if (hasXY) {
          body.x = Math.round(a.x)
          body.y = Math.round(a.y)
        }
        if (a.text !== undefined) body.text = String(a.text)
        if (a.key !== undefined) body.key = String(a.key)
        if (a.verify) body.verify = String(a.verify)
        if (Number.isFinite(a.waitMs)) body.waitMs = a.waitMs
        if (a.autoRescan === true) body.autoRescan = true
        if (a.retryOnNoChange === true) body.retryOnNoChange = true
        try {
          const d = await side.call('/act', body, 30000, { allowNotOk: true, retryOnNetErr: false })
          syncEmergencyStateFromData(d)
          return { text: renderAction(d), data: d }
        } catch (err) {
          const msg = String(err?.message ?? err)
          syncEmergencyStateFromData({ error: msg })
          if (/EMERGENCY_STOPPED/i.test(msg)) {
            return { text: `动作失败：${msg}`, data: { ok: false, error: msg } }
          }
          return {
            text: `键鼠动作通信失败（${msg}）：是否已执行未知，先看屏幕确认当前界面状态后再决定下一步操作。`,
            data: { ok: false, executionUnknown: true, error: msg },
          }
        }
      },
    })

    tools.register({
      name: 'vision_watch',
      description:
        '余光：后台盯屏幕变化（纯差分，不调模型），变了就往当前会话投一条 [余光] 消息（agent.followup）。' +
        '默认关闭；静止屏幕零事件。刹车：冷却 cooldownMs、每小时上限 maxPerHour、只看指定窗口 windowMatch、静默到 quietUntil。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          action: { type: 'string', description: 'start / stop / status / snap（默认 status）' },
          intervalMs: { type: 'number', description: '采样间隔，默认 2000ms（300–60000）' },
          threshold: { type: 'number', description: '变化比例阈值，默认 0.02（至少 2% 的块变了才算；另有≥8 块的最小变化量）' },
          cooldownMs: { type: 'number', description: '两条注入的最小间隔，默认 45000ms' },
          maxPerHour: { type: 'number', description: '每小时最多注入几条，默认 40' },
          windowMatch: { type: 'string', description: '只盯标题包含此关键词的窗口（空=任意）' },
          quietUntil: { type: 'string', description: '静默到这个时刻：Unix 毫秒，或 "23:00" 这种写法' },
          autoUnderstand: { type: 'boolean', description: '每次变化追加 vision_understand 摘要（默认 false，费 token）' },
          textTrack: { type: 'boolean', description: '变化时对变化区域做一次 OCR，报「哪行字变了」；默认 true（textTrack:false 退化成纯像素事件）' },
          profile: { type: 'string', description: '档位：energy / standard / performance（不传沿用当前档位；显式给的单项参数优先于档位）' },
        },
      },
      output: LOOK_OUTPUT,
      async execute(args, run) {
        const a = args && typeof args === 'object' ? args : {}
        const action = String(a.action || 'status').toLowerCase()
        if (action === 'start') {
          watch.agent = (run && run.agent) || null
          const sess = watch.agent && watch.agent.session
          watch.sessionId = (sess && ((sess.header && sess.header.id) || sess.id)) || null
          const body = {}
          for (const k of ['intervalMs', 'threshold', 'cooldownMs', 'maxPerHour', 'windowMatch']) {
            if (a[k] !== undefined && a[k] !== null && a[k] !== '') body[k] = a[k]
          }
          if (a.textTrack === false) body.textTrack = false
          if (a.profile) body.profile = String(a.profile)
          const quiet = parseWhen(a.quietUntil)
          if (quiet !== undefined) body.quietUntil = quiet
          const st = await side.call('/watch/start', body, 15000)
          watch.cfg = Object.assign({}, st.cfg || {}, { autoUnderstand: a.autoUnderstand === true })
          // 起点必须是「当前队列末尾」，否则 stop→start 会把旧事件再注入一遍。
          let baseSeq = Number(st.seq)
          if (!Number.isFinite(baseSeq)) {
            const s0 = await side.call('/watch/status', {}, 8000)
            baseSeq = Number(s0.seq)
          }
          watch.lastEventId = Number.isFinite(baseSeq) ? baseSeq : 0
          watch.injectedSeqs = new Set()
          watch.startedAt = Date.now()
          watch.stats = { polls: 0, events: 0, injected: 0, failed: 0, skipped: 0 }
          watch.lastError = ''
          stopWatchTimer()
          watch.running = true
          const pollMs = Math.max(300, Math.min(1000, Number(watch.cfg.intervalMs) || 2000))
          watch.timer = setInterval(() => { void pollWatch() }, pollMs)
          if (watch.timer && typeof watch.timer.unref === 'function') watch.timer.unref()
          const status = await side.call('/watch/status', {}, 8000)
          return { text: renderWatch(status), data: status }
        }
        if (action === 'stop') {
          stopWatchTimer()
          const st = await side.call('/watch/stop', {}, 8000)
          const status = await side.call('/watch/status', {}, 8000)
          return { text: renderWatch(status), data: status }
        }
        if (action === 'snap') {
          const d = await side.call('/watch/snap', {}, 15000)
          const lines = [`余光快照｜${d.frame || '(没存)'}`]
          if (d.window) lines.push(`窗口：${d.window}`)
          if (typeof d.score === 'number') lines.push(`相对上一帧：score ${d.score.toFixed(3)}`)
          return { text: lines.join('\n'), data: d }
        }
        const status = await side.call('/watch/status', {}, 8000)
        return { text: renderWatch(status), data: status }
      },
    })

    tools.register({
      name: 'vision_profile',
      description:
        '查看/切换性能档位（energy / standard / performance）。切换会按新线程数重建 OCR 引擎（约 1 秒），不重启 DSH，并写回 omnivision.config.json。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          action: { type: 'string', description: 'get（默认）/ set' },
          profile: { type: 'string', description: 'energy / standard / performance（action=set 时必填）' },
        },
      },
      output: LOOK_OUTPUT,
      async execute(args) {
        const a = args && typeof args === 'object' ? args : {}
        const action = String(a.action || 'get').toLowerCase()
        if (action === 'set') {
          const pp = String(a.profile || '').toLowerCase()
          if (!['energy', 'standard', 'performance'].includes(pp)) {
            return { text: '档位只能是 energy / standard / performance', data: { ok: false } }
          }
          const d = await applyProfile(pp, { persist: true })
          return { text: renderProfileText({ ...d, allowCloud: readLiveAllowCloud() }), data: d }
        }
        const h = await side.call('/health')
        return {
          text: renderProfileText({ ok: true, profile: h.profile, allowCloud: h.allowCloud === true, threads: (h.onnx || {}).threads, oldThreads: null, rebuilt: false }),
          data: h,
        }
      },
    })

    tools.register({
      name: 'vision_status',
      description: '看通用视觉层自己的状态：Python/OCR 是否就绪、屏幕尺寸、缓存命中计数、截图目录。排查「为什么没识别出来」先用它。',
      parameters: { type: 'object', additionalProperties: false, properties: {} },
      output: LOOK_OUTPUT,
      async execute(_args, run) {
        bindSessionFromRun(run)
        let d
        try {
          d = await side.call('/health')
        } catch (err) {
          const msg = String(err?.message ?? err)
          side.lastBootError = msg
          side.hotkeyWarning = `⚠ 视觉 sidecar 未就绪，急停热键不可用：${msg}`
          return {
            text: side.hotkeyWarning,
            data: { ok: false, hotkeyAvailable: false, hotkeyWarning: side.hotkeyWarning, error: msg },
          }
        }
        syncEmergencyStateFromData(d)
        d.sidecarPort = side.port || 0
        if (side.hotkeyWarning) d.hotkeyWarning = side.hotkeyWarning
        d.configProfile = readLiveProfile()
        d.appliedProfile = runtime.profile
        d.profileMismatch = d.configProfile !== d.appliedProfile
        let text = renderStatus(d)
        if (d.profileMismatch) text += `\n⚠ 配置档位 ${d.configProfile} ≠ 实际生效 ${d.appliedProfile}（设置页刚改完时会短暂不一致）`
        try {
          const disk = statSync(join(HERE, 'sidecar', 'omnivisiond.py')).mtimeMs / 1000
          d.sidecarCodeMtime = side.codeMtime || 0
          d.diskCodeMtime = Math.round(disk * 10) / 10
          if (d.sidecarCodeMtime && Math.abs(disk - d.sidecarCodeMtime) > 1) {
            d.codeStale = true
            const stale = `\n⚠ sidecar 跑的还是旧代码（进程 ${new Date(d.sidecarCodeMtime * 1000).toLocaleTimeString('zh-CN')}，磁盘 ${new Date(disk * 1000).toLocaleTimeString('zh-CN')}）——重启 DSH 让 Python 换新`
            text += stale
          }
        } catch {}
        return { text, data: d }
      },
    })

    tools.register({
      name: 'companion_mode',
      description:
        '切换全感官伴侣模式（适配 DeepSeek-V4.1-Flash 原生多模态）：passive（待机）/ watch（陪追剧：2x2宫格+系统音频转写）/ game_turn（慢节奏回合/卡牌代打）/ game_action（动作游戏快慢双系统）。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          mode: { type: 'string', description: 'passive / watch / game_turn / game_action' },
          windowMatch: { type: 'string', description: '目标窗口标题关键词（隐私与安全白名单锁定，强烈建议填写）' },
          maxFramesPerHour: { type: 'number', description: '每小时最大推帧预算上限，默认 120' },
          sheetIntervalS: { type: 'number', description: '追剧拼图推送间隔（秒），默认 14' },
          diffThreshold: { type: 'number', description: '64x40 帧差阈值，默认 4.5' },
          enableAudio: { type: 'boolean', description: 'watch 模式是否启动 WASAPI 系统内录转写，默认 true' },
          reflexPreset: { type: 'string', description: 'game_action 模式下同时加载的快反射预设 id（如 generic_hp_potion）' },
          reflexMode: { type: 'string', description: '快反射子模式，如 normal / dodge_priority / paused' },
          reflexDryRun: { type: 'boolean', description: '快反射是否干跑（默认 true 仅检测记录不真按键；传 false 才真按键）' },
          attachImage: { type: 'boolean', description: '是否通过 DSH attachments API 注册后直传原生 {type:image, attachment:{attachmentId}} 块（绝不注入裸 image_url；注册不可用时自动降级路径占位），默认 false' },
          enableTts: { type: 'boolean', description: '是否开启语音播报 TTS' },
          ttsPreset: { type: 'string', description: 'TTS 预设 id（edge_tts / gpt_sovits / fish_speech / cosyvoice / windows_sapi）' },
          enablePtt: { type: 'boolean', description: '是否开启按住说话语音插话（复用本地 SenseVoiceSmall）' },
          pttHotkey: { type: 'string', description: 'PTT 快捷键（ralt / rctrl / f8 / f9 / f10 / xbutton1 / xbutton2），默认 ralt' },
        },
        required: ['mode'],
      },
      output: LOOK_OUTPUT,
      async execute(args, run) {
        const a = args && typeof args === 'object' ? args : {}
        const mode = String(a.mode || 'passive').toLowerCase()
        bindSessionFromRun(run)
        if (typeof a.attachImage === 'boolean') companion.attachImage = a.attachImage
        if (a.attachImageFormat) companion.attachImageFormat = String(a.attachImageFormat)
        const d = await side.call('/companion/mode', a, 20000, { allowNotOk: true })
        if (d?.ok) {
          companion.mode = d.mode || mode
          if (typeof d.ptt?.enabled === 'boolean') companion.pttEnabled = d.ptt.enabled
          if (companion.mode === 'passive' && !companion.pttEnabled) {
            stopCompanionTimer()
          } else if (!companion.running) {
            startCompanionPoller(d.eventSeq || 0)
          }
        }
        return { text: d?.ok ? renderCompanionStatus(d) : `切换模式失败：${d?.error || '未知错误'}`, data: d }
      },
    })

    tools.register({
      name: 'companion_watch_frame',
      description: '立即抓取当前窗口画面拼成 2x2 时间戳宫格图，并附带近期系统音频转写台词（供原生视觉直读，不经过千问/OCR 中间层）。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          sinceTs: { type: 'number', description: '只返回该 Unix 秒时间戳之后的台词（默认 0 返回最近 12 句）' },
          limit: { type: 'number', description: '最多返回几句台词，默认 12' },
        },
      },
      output: LOOK_OUTPUT,
      async execute(args) {
        const a = args && typeof args === 'object' ? args : {}
        const d = await side.call('/companion/contact_sheet', a, 15000, { allowNotOk: true })
        if (!d?.ok) return { text: `抓帧失败：${d?.error || '未知错误'}`, data: d }
        const lines = [
          `已生成 2x2 宫格图（含 ${d.framesPacked} 帧）：${d.frame}`,
          `窗口：${d.window}｜建议 reasoning_effort=${d.reasoningEffort}`,
        ]
        if (d.transcript) lines.push(`近期台词：\n${d.transcript}`)
        return { text: lines.join('\n'), data: d }
      },
    })

    tools.register({
      name: 'companion_game_act',
      description:
        '游戏专用硬件扫描码执行器（DirectInput Set-1）：支持 tap/hold/mouse_rel/mouse_click/sequence/release_all/emergency_stop。自带前台窗口锁、5秒单键上限、30秒连招上限与全局 F12 急停（急停后仅允许用户手动执行 /omnivision reset 解除，模型工具无权解除）。仅限单机/允许自动化场景。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          action: { type: 'string', description: 'tap / hold / mouse_rel / mouse_click / sequence / release_all / emergency_stop' },
          key: { type: 'string', description: '按键名（如 w/a/s/d/space/enter/esc/f1/up）' },
          durationMs: { type: 'number', description: '按住时长毫秒（硬上限 5000ms）' },
          dx: { type: 'number', description: 'mouse_rel 相对水平位移（3D 视角转向）' },
          dy: { type: 'number', description: 'mouse_rel 相对垂直位移' },
          steps: {
            description: 'mouse_rel 时为插值步数（数字）；sequence 时为动作步骤数组（最多 20 步）',
          },
          button: { type: 'string', description: 'mouse_click 键位：left / right / middle' },
          holdMs: { type: 'number', description: 'mouse_click 按下时长毫秒' },
          dryRun: { type: 'boolean', description: '干跑测试模式（不发送真实键鼠事件，返回校验与模拟日志）' },
          reason: { type: 'string', description: 'emergency_stop 触发原因说明' },
        },
        required: ['action'],
      },
      output: LOOK_OUTPUT,
      async execute(args) {
        const a = args && typeof args === 'object' ? args : {}
        const op = String(a.action || '').trim().toLowerCase()
        if (op === 'reset_stop' || op === 'reset' || op === 'unlock') {
          return {
            text: '拒绝执行：解除急停只能由用户手动输入 /omnivision reset 或点击面板「解急停」按钮完成，模型工具无权解除急停。',
            data: { ok: false, error: 'RESET_STOP_USER_ONLY' },
          }
        }
        if (op === 'emergency_stop') {
          companion.emergencyStopped = true
          companion.mode = 'passive'
          companion.pushPaused = false
          stopCompanionTimer()
          const persisted = writePersistedEmergencyStop(estopFilePath, String(a.reason || 'TOOL_ESTOP'))
          const safeArgs = { ...a, userInitiated: false }
          try {
            const d = await side.call('/companion/game/act', safeArgs, 35000, { allowNotOk: true, retryOnNetErr: true })
            syncEmergencyStateFromData(d)
            if (!d?.ok) return { text: `急停已在宿主落盘，但 sidecar 返回失败：${d?.error || '未知错误'}`, data: { ...d, persisted: persisted.ok } }
            return { text: `⛔ 已触发急停并持久化锁定（请用户执行 /omnivision reset 解除）`, data: { ...d, persisted: persisted.ok } }
          } catch (err) {
            const msg = String(err?.message ?? err)
            return {
              text: `⛔ 已在宿主侧记录并持久化急停锁定（当前 sidecar 未运行：${msg}；重启 DSH 或 sidecar 恢复后急停均持续生效，请用户执行 /omnivision reset 解除）`,
              data: { ok: true, emergencyStopped: true, persisted: persisted.ok, sidecarPending: true, sidecarError: msg },
            }
          }
        }
        if (companion.emergencyStopped) {
          return {
            text: '游戏操作未执行：EMERGENCY_STOPPED: 已急停锁定，请用户执行 /omnivision reset 解除',
            data: { ok: false, error: 'EMERGENCY_STOPPED' },
          }
        }
        const safeArgs = { ...a, userInitiated: false }
        try {
          const d = await side.call('/companion/game/act', safeArgs, 35000, { allowNotOk: true, retryOnNetErr: false })
          syncEmergencyStateFromData(d)
          if (!d?.ok) return { text: `游戏操作未执行：${d?.error || '未知错误'}`, data: d }
          const text = `游戏执行 OK｜${d.action || a.action}${d.key ? ` key=${d.key}` : ''}${d.durationMs ? ` ${d.durationMs}ms` : ''}${d.clamped ? ' (已触发5s安全截断)' : ''}${d.dryRun ? ' [dryRun]' : ''}`
          return { text, data: d }
        } catch (err) {
          const msg = String(err?.message ?? err)
          syncEmergencyStateFromData({ error: msg })
          if (/EMERGENCY_STOPPED/i.test(msg)) {
            return { text: `游戏操作未执行：${msg}`, data: { ok: false, error: msg } }
          }
          return {
            text: `游戏键鼠操作通信失败（${msg}）：是否已执行未知，先看屏幕确认当前画面状态后再决定下一步操作。`,
            data: { ok: false, executionUnknown: true, error: msg },
          }
        }
      },
    })

    tools.register({
      name: 'companion_reflex',
      description: '动作游戏本地快系统（20-60 FPS ROI 规则反射层）：list（列出游戏预设）/ start / stop / set_mode / status。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          action: { type: 'string', description: 'list / start / stop / set_mode / status' },
          preset: { type: 'string', description: '预设 id（如 generic_hp_potion）' },
          mode: { type: 'string', description: '反射子模式（如 normal / dodge_priority / paused）' },
          dryRun: { type: 'boolean', description: '干跑模式（默认 true：只检测并记录触发，不发送真实按键；确认规则无误后传 false 才真按键）' },
        },
        required: ['action'],
      },
      output: LOOK_OUTPUT,
      async execute(args) {
        const a = args && typeof args === 'object' ? args : {}
        const op = String(a.action || 'status').toLowerCase()
        const d = await side.call(`/companion/reflex/${op}`, a, 15000, { allowNotOk: true })
        if (!d?.ok) return { text: `快反射失败：${d?.error || '未知错误'}`, data: d }
        if (op === 'list') {
          const items = (d.presets || []).map((p) => `- ${p.id}: ${p.name} [${p.genre}] (${p.rules} 条规则)`).join('\n')
          return { text: items || '暂无游戏预设（可在 presets/games/ 添加 JSON）', data: d }
        }
        return { text: `快反射状态：${d.running ? '运行中' : '已停止'}｜预设 ${d.preset || '无'}｜模式 ${d.reflexMode || 'normal'}｜${d.dryRun === false ? 'LIVE实操' : 'dryRun仅记录'}｜累计触发 ${d.triggers ?? 0} 次`, data: d }
      },
    })

    tools.register({
      name: 'vision_ocr_crop',
      description: '按需局部高清放大 OCR：只裁剪屏幕矩形 [x,y,w,h] 放大 2 倍后跑 RapidOCR，专用于核对游戏血条数字、技能冷却、极小字幕，避免全屏 OCR 噪声。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          rect: { type: 'array', items: { type: 'number' }, description: '绝对像素矩形 [x, y, w, h]' },
          scale: { type: 'number', description: '放大倍数（1.0~3.0），默认 2.0' },
          minScore: { type: 'number', description: 'OCR 置信度阈值，默认 0.45' },
        },
        required: ['rect'],
      },
      output: LOOK_OUTPUT,
      async execute(args) {
        const a = args && typeof args === 'object' ? args : {}
        const d = await side.call('/ocr_crop', a, 15000, { allowNotOk: true })
        if (!d?.ok) return { text: `局部 OCR 失败：${d?.error || '未知错误'}`, data: d }
        return { text: `局部 OCR [${(d.rect || []).join(',')}]：${d.text || '(未识别到文字)'}\n裁切图：${d.frame}`, data: d }
      },
    })

    tools.register({
      name: 'companion_speak',
      description:
        '语音播报一句话：自动跳过 [SILENT]，按标点分句流式走 TTS（若 TTS 尚未开启会自动开启）。注：本工具仅进行语音播报，不推送屏幕弹幕层。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          text: { type: 'string', description: '要朗读的口语文本（[SILENT] 将自动静默跳过）' },
          interrupt: { type: 'boolean', description: '是否打断正在播放的上一句，默认 false' },
          danmaku: { type: 'boolean', description: '已停用（无前端弹幕读取方，本工具不推送屏幕弹幕；仅保留参数兼容）' },
          autoEnable: { type: 'boolean', description: 'TTS 处于关闭时是否自动开启并朗读，默认 true' },
          force: { type: 'boolean', description: '单次强制朗读（不改变开关状态），默认 false' },
          dryRun: { type: 'boolean', description: '干跑测试（仅记录不发声）' },
        },
        required: ['text'],
      },
      output: LOOK_OUTPUT,
      async execute(args, run) {
        bindSessionFromRun(run)
        const a = args && typeof args === 'object' ? { autoEnable: true, ...args, danmaku: false } : { autoEnable: true, danmaku: false }
        const d = await side.call('/companion/tts/speak', a, 15000, { allowNotOk: true })
        if (!d?.ok) return { text: `语音播报失败：${d?.error || '未知错误'}`, data: d }
        if (d.skipped) return { text: `已静默跳过（${d.reason || 'SILENT'}）`, data: d }
        return {
          text: `已入队播报 ${d.queued} 句（预设 ${d.preset}${d.autoEnabled ? '｜已自动开启 TTS' : ''}${d.dryRun ? ' [dryRun]' : ''}）`,
          data: d,
        }
      },
    })

    tools.register({
      name: 'companion_tts',
      description: '管理伴侣语音播报（TTS）：speak（播报并自动开启TTS）/ list（列出预设）/ config（切换预设或开关）/ interrupt（立刻闭嘴打断）/ status。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          action: { type: 'string', description: 'speak / list / config / interrupt / status' },
          text: { type: 'string', description: 'action=speak 时要朗读的文本' },
          interrupt: { type: 'boolean', description: 'action=speak 时是否打断上一句' },
          danmaku: { type: 'boolean', description: '已停用（无前端弹幕读取方，当前不推送屏幕弹幕；仅保留参数兼容）' },
          autoEnable: { type: 'boolean', description: 'action=speak 时若 TTS 未开启是否自动开启，默认 true' },
          preset: { type: 'string', description: '预设 id（edge_tts / gpt_sovits / fish_speech / cosyvoice / windows_sapi）' },
          enabled: { type: 'boolean', description: '开启或关闭 TTS' },
          dryRun: { type: 'boolean', description: '干跑模式（仅记录不发声）' },
        },
        required: ['action'],
      },
      output: LOOK_OUTPUT,
      async execute(args) {
        const a = args && typeof args === 'object' ? args : {}
        const op = String(a.action || 'status').toLowerCase()
        const body = op === 'speak' ? { autoEnable: true, ...a, danmaku: false } : a
        const d = await side.call(`/companion/tts/${op}`, body, 15000, { allowNotOk: true })
        if (!d?.ok) return { text: `TTS 操作失败：${d?.error || '未知错误'}`, data: d }
        if (op === 'speak') {
          if (d.skipped) return { text: `已静默跳过（${d.reason || 'SILENT'}）`, data: d }
          return {
            text: `已入队播报 ${d.queued} 句（预设 ${d.preset}${d.autoEnabled ? '｜已自动开启 TTS' : ''}${d.dryRun ? ' [dryRun]' : ''}）`,
            data: d,
          }
        }
        if (op === 'list') {
          const items = (d.presets || []).map((p) => `- ${p.id}: ${p.name} [${p.provider}]`).join('\n')
          return { text: `当前预设：${d.current}\n${items}`, data: d }
        }
        if (op === 'interrupt') return { text: '🔇 已打断当前语音播报并清空播报队列', data: d }
        return { text: `TTS：${d.enabled ? '开' : '关'}｜预设 ${d.preset}（${d.provider}）｜已播 ${d.spokenCount ?? 0} 句｜静默跳过 ${d.skippedSilent ?? 0} 次`, data: d }
      },
    })

    tools.register({
      name: 'companion_ptt',
      description: '管理「按住说话（Push-to-Talk）」语音插话（复用本地 SenseVoiceSmall，零额外模型体积）：enable / disable / status / simulate。按下快捷键会自动暂停推帧并打断 TTS。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          action: { type: 'string', description: 'enable / disable / status / simulate' },
          hotkey: { type: 'string', description: '快捷键：ralt（默认）/ rctrl / f8 / f9 / f10 / xbutton1 / xbutton2' },
          text: { type: 'string', description: 'action=simulate 时模拟的语音转写文本' },
        },
        required: ['action'],
      },
      output: LOOK_OUTPUT,
      async execute(args, run) {
        const a = args && typeof args === 'object' ? args : {}
        const op = String(a.action || 'status').toLowerCase()
        bindSessionFromRun(run)
        const d = await side.call(`/companion/ptt/${op}`, a, 15000, { allowNotOk: true })
        if (!d?.ok) return { text: `PTT 操作失败：${d?.error || '未知错误'}`, data: d }
        if (op === 'enable') {
          companion.pttEnabled = true
          companion.pttHotkey = String(a.hotkey || d.hotkey || companion.pttHotkey || 'ralt')
          if (!companion.running) startCompanionPoller(companion.lastSeq || 0)
        } else if (op === 'disable') {
          companion.pttEnabled = false
          if (companion.mode === 'passive') stopCompanionTimer()
        } else if (op === 'simulate') {
          if (!companion.running) startCompanionPoller(companion.lastSeq || 0)
          return { text: `🎙 已模拟语音插话：「${d.text}」`, data: d }
        }
        return { text: `按住说话(PTT)：${d.enabled ? `已开启（热键 ${d.hotkey}）` : '已关闭'}｜累计插话 ${d.utterances ?? 0} 次`, data: d }
      },
    })

    tools.register({
      name: 'companion_gamepad_act',
      description:
        '虚拟 Xbox 360 手柄执行器（需可选安装 vgamepad + ViGEmBus，未装时可 dryRun 干跑）：支持 button / stick / trigger / sequence / reset(仅摇杆按键归中，不解急停) / emergency_stop / status。与键鼠共享同等安全护栏：前台窗口锁、5秒单键上限、20步连招上限、断连不自动重试、全局 F12 急停归中（急停后仅用户可执行 /omnivision reset 解除，模型工具无权解除）。仅限单机/允许自动化场景。',
      parameters: {
        type: 'object',
        additionalProperties: false,
        properties: {
          action: { type: 'string', description: 'button / stick / trigger / sequence / reset / neutral / release_all / emergency_stop / status' },
          button: { type: 'string', description: '手柄按键：a/b/x/y/lb/rb/ls/rs/start/back/guide/up/down/left/right' },
          stick: { type: 'string', description: '摇杆：left / right' },
          x: { type: 'number', description: '摇杆 X 轴 [-1.0, 1.0]' },
          y: { type: 'number', description: '摇杆 Y 轴 [-1.0, 1.0]' },
          trigger: { type: 'string', description: '扳机：lt / rt' },
          value: { type: 'number', description: '扳机力度 [0.0, 1.0]' },
          durationMs: { type: 'number', description: '持续时长毫秒（硬上限 5000ms）' },
          steps: { type: 'array', description: 'sequence 动作数组（最多 20 步）', items: { type: 'object', additionalProperties: true } },
          dryRun: { type: 'boolean', description: '干跑测试模式（不发送真实手柄信号）' },
          reason: { type: 'string', description: 'emergency_stop 触发原因说明' },
        },
        required: ['action'],
      },
      output: LOOK_OUTPUT,
      async execute(args, run) {
        bindSessionFromRun(run)
        const a = args && typeof args === 'object' ? args : {}
        const op = String(a.action || '').trim().toLowerCase()
        if (op === 'reset_stop' || op === 'unlock') {
          return {
            text: '拒绝执行：解除急停只能由用户手动输入 /omnivision reset 或点击面板「解急停」按钮完成，模型工具无权解除急停。',
            data: { ok: false, error: 'RESET_STOP_USER_ONLY' },
          }
        }
        if (op === 'emergency_stop') {
          companion.emergencyStopped = true
          companion.mode = 'passive'
          companion.pushPaused = false
          stopCompanionTimer()
          const persisted = writePersistedEmergencyStop(estopFilePath, String(a.reason || 'GAMEPAD_TOOL_ESTOP'))
          const safeArgs = { ...a, userInitiated: false }
          try {
            const d = await side.call('/companion/gamepad/act', safeArgs, 35000, { allowNotOk: true, retryOnNetErr: true })
            syncEmergencyStateFromData(d)
            if (!d?.ok) return { text: `急停已在宿主落盘，但 sidecar 返回失败：${d?.error || '未知错误'}`, data: { ...d, persisted: persisted.ok } }
            return { text: '⛔ 已触发急停并归中手柄、持久化锁定（请用户执行 /omnivision reset 解除）', data: { ...d, persisted: persisted.ok } }
          } catch (err) {
            const msg = String(err?.message ?? err)
            return {
              text: `⛔ 已在宿主侧记录并持久化急停锁定（当前 sidecar 未运行：${msg}；重启 DSH 或 sidecar 恢复后急停均持续生效，请用户执行 /omnivision reset 解除）`,
              data: { ok: true, emergencyStopped: true, persisted: persisted.ok, sidecarPending: true, sidecarError: msg },
            }
          }
        }
        const isNeutralOrStatus = op === 'status' || op === 'reset' || op === 'neutral' || op === 'release_all'
        if (!isNeutralOrStatus && companion.emergencyStopped) {
          return {
            text: '虚拟手柄未执行：EMERGENCY_STOPPED: 已急停锁定，请用户执行 /omnivision reset 解除',
            data: { ok: false, error: 'EMERGENCY_STOPPED' },
          }
        }
        const safeArgs = { ...a, userInitiated: false }
        try {
          const d = await side.call('/companion/gamepad/act', safeArgs, 35000, {
            allowNotOk: true,
            retryOnNetErr: op === 'status',
          })
          syncEmergencyStateFromData(d)
          if (!d?.ok) return { text: `虚拟手柄未执行：${d?.error || '未知错误'}`, data: d }
          const text = `虚拟手柄 OK｜${d.action || a.action}${d.button ? ` btn=${d.button}` : ''}${d.stick ? ` ${d.stick}(${d.x},${d.y})` : ''}${d.trigger ? ` ${d.trigger}=${d.value}` : ''}${d.neutral ? ' 已归中' : ''}${d.dryRun ? ' [dryRun]' : ''}`
          return { text, data: d }
        } catch (err) {
          const msg = String(err?.message ?? err)
          syncEmergencyStateFromData({ error: msg })
          if (/EMERGENCY_STOPPED/i.test(msg)) {
            return { text: `虚拟手柄未执行：${msg}`, data: { ok: false, error: msg } }
          }
          return {
            text: `游戏手柄操作通信失败（${msg}）：是否已执行未知，先看屏幕确认当前画面状态后再决定下一步操作。`,
            data: { ok: false, executionUnknown: true, error: msg },
          }
        }
      },
    })

  })

  // ---------------- 斜杠命令注册（v0.16.12：可选注入 + 禁止静默跳过） ----------------
  // @dsh-api ctx.inject(['commands'], ...) — 出处：dsh-practices.md（可选服务用 ctx.inject），commands.register 签名：未验证
  const COMMAND_DEF = {
    name: 'omnivision',
    description: 'OmniVision 全感官伴侣层：档位 / 模式切换(追剧/代打) / 急停与复位 / TTS / PTT / 余光 / 状态',
    input: { hint: '[status] | [mode status|passive|watch|game_turn|game_action <窗口>] | [stop|reset] | [pause|resume] | [bargein pause|resume <秒>] | [preset list|stop|<id>] | [speak <话>] | [tts on|off|stop|list|status|<预设>] | [ptt on|off|status [热键]] | [profile energy|standard|performance] | [watch on|off|status]' },
    handler: async (invocation) => {
      const raw = String(invocation?.rawInput ?? '').trim()
      const parts = raw.split(/\s+/).filter(Boolean)
      const sub = (parts[0] || 'status').toLowerCase()
      bindSessionFromRun(invocation)
      try {
        if (sub === 'mode') {
          const mode = (parts[1] || 'status').toLowerCase()
          if (mode === 'status') {
            const st = await side.call('/companion/status', {}, 8000)
            return { kind: 'success', text: renderCompanionStatus(st) }
          }
          if (invocation?.agent) {
            companion.agent = invocation.agent
            const sess = invocation.agent.session
            companion.sessionId = (sess && ((sess.header && sess.header.id) || sess.id)) || companion.sessionId
          }
          const windowMatch = parts.slice(2).join(' ').trim()
          const body = { mode }
          if (windowMatch) body.windowMatch = windowMatch
          const d = await side.call('/companion/mode', body, 20000, { allowNotOk: true })
          if (!d?.ok) return { kind: 'error', text: '切换伴侣模式失败：' + (d?.error || '未知错误') }
          companion.mode = d.mode || mode
          if (typeof d.ptt?.enabled === 'boolean') companion.pttEnabled = d.ptt.enabled
          if (companion.mode === 'passive' && !companion.pttEnabled) { companion.pushPaused = false; stopCompanionTimer() }
          else if (!companion.running) startCompanionPoller(d.eventSeq || 0)
          return { kind: 'success', text: renderCompanionStatus(d) }
        }
        if (sub === 'stop' || sub === 'estop') {
          companion.emergencyStopped = true
          companion.mode = 'passive'
          companion.pushPaused = false
          stopCompanionTimer()
          writePersistedEmergencyStop(estopFilePath, 'SLASH_CMD')
          try {
            const d = await side.call('/companion/game/act', { action: 'emergency_stop', reason: 'SLASH_CMD' }, 8000, { allowNotOk: true, retryOnNetErr: true })
            await side.call('/companion/mode', { mode: 'passive' }, 8000, { allowNotOk: true }).catch(() => {})
            return { kind: 'success', text: `⛔ 已触发一键急停并落盘锁定：松开所有按键并切回 passive 待机（释放：${(d?.released || []).join(', ') || '无'}）。恢复游戏控制请执行 /omnivision reset` }
          } catch (err) {
            const msg = String(err?.message ?? err)
            return { kind: 'success', text: `⛔ 已在宿主侧触发并落盘一键急停（当前 sidecar 未运行：${msg}；重启 DSH 或 sidecar 恢复后急停均持续生效）。恢复游戏控制请执行 /omnivision reset` }
          }
        }
        if (sub === 'reset' || sub === 'unlock') {
          const d = await side.call('/companion/game/act', { action: 'reset_stop', userInitiated: true }, 8000, { allowNotOk: true })
          if (d?.ok) {
            companion.emergencyStopped = false
            clearPersistedEmergencyStop(estopFilePath)
            if (typeof d.pttEnabled === 'boolean') companion.pttEnabled = d.pttEnabled
            if (companion.pttEnabled && !companion.running) {
              startCompanionPoller(Number.isFinite(Number(d.eventSeq)) ? Number(d.eventSeq) : (companion.lastSeq || 0))
            }
          }
          const pttNote = d?.ok && companion.pttEnabled ? '（PTT 连麦投递已自动恢复）' : ''
          return { kind: d?.ok ? 'success' : 'error', text: d?.ok ? `✅ 已解除游戏急停锁定，可重新切入代打模式${pttNote}` : `复位失败：${d?.error || '未知错误'}` }
        }
        if (sub === 'pause') {
          companion.pushPaused = true
          await side.call('/companion/barge_in', { action: 'pause', durationS: 0 }, 8000)
          return { kind: 'success', text: '⏸ 已手动暂停自动推帧（不再向会话队列灌帧，随时点「恢复推送」或发 /omnivision resume 恢复）' }
        }
        if (sub === 'resume') {
          companion.pushPaused = false
          await side.call('/companion/barge_in', { action: 'resume' }, 8000)
          return { kind: 'success', text: '▶ 已恢复自动推帧' }
        }
        if (sub === 'sanitize' || sub === 'clean') {
          return {
            kind: 'success',
            text: `ℹ v${'0.17.12'} 已退役手动 sanitize：DSH 会话日志不可运行时改写，且 agent/pre-step 仅拦截本轮新增消息（防新毒，不改存量历史；已挂载=${companion.preStepHooked}｜拦截 ${companion.stats.preStepCalls} 次｜降级 ${companion.stats.preStepRewritten} 块）。若旧会话已含历史 image_url 毒块，请归档开新会话，或完全退出 DSH 后运行 node tools/repair_dsh_session.mjs --strip-images <session.v4.jsonl.zstd> 离线修复。`,
          }
        }
        if (sub === 'bargein') {
          const op = (parts[1] || 'pause').toLowerCase()
          const dur = Number(parts[2]) || 20
          const d = await side.call('/companion/barge_in', { action: op, durationS: dur }, 8000)
          return { kind: 'success', text: d.paused ? `⏸ 已暂停自动推帧 ${dur} 秒（插话优先）` : '▶ 已恢复自动推帧' }
        }
        if (sub === 'preset') {
          const op = (parts[1] || 'list').toLowerCase()
          if (op === 'list') {
            const d = await side.call('/companion/reflex/list', {}, 8000)
            const txt = (d.presets || []).map((p) => `- ${p.id}: ${p.name} [${p.genre}]`).join('\n') || '暂无预设'
            return { kind: 'success', text: txt }
          }
          if (op === 'stop') {
            await side.call('/companion/reflex/stop', {}, 8000)
            return { kind: 'success', text: '已停止本地快反射引擎' }
          }
          const isLive = parts.slice(2).some((x) => x.toLowerCase() === 'live')
          const rfxMode = parts[2] && !['live', 'dry', 'dryrun'].includes(parts[2].toLowerCase()) ? parts[2] : 'normal'
          const d = await side.call('/companion/reflex/start', { preset: parts[1], mode: rfxMode, dryRun: !isLive }, 10000, { allowNotOk: true })
          return { kind: d?.ok ? 'success' : 'error', text: d?.ok ? `已启动快反射预设：${d.preset} (${d.reflexMode}｜${d.dryRun ? 'dryRun 仅记录，加 live 才真按键' : 'LIVE 实操'})` : `启动预设失败：${d?.error}` }
        }
        if (sub === 'speak') {
          const text = parts.slice(1).join(' ').trim()
          if (!text) return { kind: 'error', text: '用法：/omnivision speak 要朗读的内容' }
          const d = await side.call('/companion/tts/speak', { text, autoEnable: true, danmaku: false }, 15000, { allowNotOk: true })
          return { kind: d?.ok ? 'success' : 'error', text: d?.skipped ? `已静默跳过（${d.reason}）` : (d?.ok ? `🔊 已入队语音播报（${d.queued} 句｜预设 ${d.preset}）` : `播报失败：${d?.error}`) }
        }
        if (sub === 'tts') {
          const op = (parts[1] || 'status').toLowerCase()
          if (op === 'on' || op === 'off') {
            const d = await side.call('/companion/tts/config', { enabled: op === 'on' }, 10000, { allowNotOk: true })
            return { kind: d?.ok ? 'success' : 'error', text: d?.ok ? `TTS 已${d.enabled ? '开启' : '关闭'}（预设 ${d.preset}）` : `操作失败：${d?.error}` }
          }
          if (op === 'stop' || op === 'mute' || op === 'interrupt') {
            await side.call('/companion/tts/interrupt', { reason: 'SLASH_CMD' }, 8000)
            return { kind: 'success', text: '🔇 已打断语音播报' }
          }
          if (op === 'list') {
            const d = await side.call('/companion/tts/list', {}, 8000)
            const txt = (d.presets || []).map((p) => `- ${p.id}: ${p.name} [${p.provider}]`).join('\n')
            return { kind: 'success', text: `当前 TTS：${d.current}\n${txt}` }
          }
          if (op === 'status') {
            const d = await side.call('/companion/tts/status', {}, 8000)
            return { kind: 'success', text: `TTS：${d.enabled ? '开' : '关'}｜预设 ${d.preset}（${d.provider}）｜已播 ${d.spokenCount ?? 0} 句` }
          }
          const d = await side.call('/companion/tts/config', { preset: parts[1], enabled: true }, 10000, { allowNotOk: true })
          return { kind: d?.ok ? 'success' : 'error', text: d?.ok ? `TTS 已切换预设 ${d.preset} 并开启` : `切换预设失败：${d?.error}` }
        }
        if (sub === 'ptt') {
          const op = (parts[1] || 'status').toLowerCase()
          if (op === 'on' || op === 'enable') {
            if (invocation?.agent) {
              companion.agent = invocation.agent
              const sess = invocation.agent.session
              companion.sessionId = (sess && ((sess.header && sess.header.id) || sess.id)) || companion.sessionId
            }
            const hk = (parts[2] || 'ralt').toLowerCase()
            const d = await side.call('/companion/ptt/enable', { hotkey: hk }, 10000, { allowNotOk: true })
            if (d?.ok) { companion.pttEnabled = true; companion.pttHotkey = String(hk || d.hotkey || 'ralt'); if (!companion.running) startCompanionPoller(companion.lastSeq || 0) }
            return { kind: d?.ok ? 'success' : 'error', text: d?.ok ? `🎙 按住说话(PTT) 已开启（热键：${d.hotkey}）` : `开启 PTT 失败：${d?.error}` }
          }
          if (op === 'off' || op === 'disable') {
            await side.call('/companion/ptt/disable', {}, 8000)
            companion.pttEnabled = false
            if (companion.mode === 'passive') stopCompanionTimer()
            return { kind: 'success', text: '🎙 按住说话(PTT) 已关闭' }
          }
          const d = await side.call('/companion/ptt/status', {}, 8000)
          return { kind: 'success', text: `按住说话(PTT)：${d.enabled ? `开（${d.hotkey}）` : '关'}｜累计插话 ${d.utterances ?? 0} 次` }
        }
        if (sub === 'danmaku') {
          return {
            kind: 'error',
            text: '⚠ /omnivision danmaku 主动推送到前端弹幕层当前未实现（因本地 sidecar 启用 Bearer 鉴权并关闭 CORS，前端不再直连 127.0.0.1；普通助手回复仍由 DOM 监听自动上弹幕）。',
          }
        }
        if (sub === 'profile') {
          const pp = (parts[1] || '').toLowerCase()
          if (!['energy', 'standard', 'performance'].includes(pp)) {
            return { kind: 'error', text: '用法：/omnivision profile energy|standard|performance' }
          }
          const d = await applyProfile(pp, { persist: true })
          return { kind: d.ok ? 'success' : 'error', text: renderProfileText({ ...d, allowCloud: readLiveAllowCloud() }) }
        }
        if (sub === 'watch') {
          const op = (parts[1] || 'status').toLowerCase()
          if (op === 'on') {
            if (invocation?.agent) watch.agent = invocation.agent
            const sess = watch.agent && watch.agent.session
            watch.sessionId = (sess && ((sess.header && sess.header.id) || sess.id)) || watch.sessionId
            const st = await side.call('/watch/start', {}, 15000)
            watch.cfg = { ...(st.cfg || {}) }
            const seq0 = Number(st.seq)
            watch.lastEventId = Number.isFinite(seq0) ? seq0 : 0
            watch.injectedSeqs = new Set()
            stopWatchTimer()
            watch.running = true
            const pollMs = Math.max(300, Math.min(1000, Number(watch.cfg.intervalMs) || 2000))
            watch.timer = setInterval(() => { void pollWatch() }, pollMs)
            if (watch.timer && typeof watch.timer.unref === 'function') watch.timer.unref()
          } else if (op === 'off') {
            stopWatchTimer()
            await side.call('/watch/stop', {}, 8000)
          }
          const st = await side.call('/watch/status', {}, 8000)
          return { kind: 'success', text: renderWatch(st) }
        }
        const h = await side.call('/health')
        syncEmergencyStateFromData(h)
        h.sidecarPort = side.port || 0
        if (side.hotkeyWarning) h.hotkeyWarning = side.hotkeyWarning
        h.configProfile = readLiveProfile()
        h.appliedProfile = runtime.profile
        h.profileMismatch = h.configProfile !== h.appliedProfile
        return { kind: 'success', text: renderStatus(h) }
      } catch (e) {
        const msg = String(e?.message ?? e)
        const hkNote = !side.alive ? '\n⚠ 视觉 sidecar 未运行，急停热键不可用。' : ''
        return { kind: 'error', text: 'OmniVision 命令失败：' + msg + hkNote }
      }
    },
  }

  let commandRegistered = false
  const registerCommandOn = (cmds, ownerCtx, via) => {
    if (!cmds || typeof cmds.register !== 'function') return false
    if (commandRegistered) return true
    const dispose = cmds.register(COMMAND_DEF)
    commandRegistered = true
    const effectOwner = typeof ownerCtx?.effect === 'function' ? ownerCtx : ctx
    try {
      effectOwner.effect?.(() => () => {
        commandRegistered = false
        try { dispose?.() } catch {}
      })
    } catch {}
    pluginLogger?.info?.(`omnivision: /omnivision 斜杠命令已注册（via=${via}）`)
    return true
  }

  const directCommands = serviceOf('commands')
  if (!registerCommandOn(directCommands, ctx, 'direct')) {
    if (typeof ctx.inject === 'function') {
      let injectedCalled = false
      ctx.inject(['commands'], (cmdCtx) => {
        injectedCalled = true
        const injectedCommands =
          cmdCtx?.commands || (typeof cmdCtx?.get === 'function' ? cmdCtx.get('commands') : null)
        if (!registerCommandOn(injectedCommands, cmdCtx, 'ctx.inject')) {
          pluginLogger?.warn?.(
            'omnivision: ctx.inject([\'commands\']) 回调已触发，但未找到有效的 commands.register，/omnivision 斜杠命令未注册（急停后 /omnivision reset 将不可用）',
          )
        }
      })
      if (!injectedCalled && !commandRegistered) {
        pluginLogger?.warn?.(
          'omnivision: commands 服务当前不可用（ctx.get(\'commands\') 为空且 ctx.inject([\'commands\']) 尚未触发），/omnivision 斜杠命令暂未注册；若宿主未提供 commands 服务则无法使用斜杠命令',
        )
      }
    } else {
      pluginLogger?.warn?.(
        'omnivision: 宿主既无 commands 服务也无 ctx.inject，/omnivision 斜杠命令未注册（急停后 /omnivision reset 不可用）',
      )
    }
  }

  // v0.16.13 (V3h): 插件加载即后台拉起 sidecar，确保加载后未调用任何工具前 F12 急停监听即已就绪；
  // 失败绝不阻塞 DSH 启动或普通对话，并明确告警「急停热键不可用」。
  void side.startInBackground('plugin-load')
}
