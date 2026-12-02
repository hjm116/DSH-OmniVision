#!/usr/bin/env node
/**
 * OmniVision Companion — DSH Offline Session Log Verifier, Repeat-Loop Rollback & Repair Tool (v0.16.7+)
 *
 * Requires Node >= 24 (or Node >= 22.15 with zlib.zstdCompressSync / zstdDecompressSync).
 * Recommended: run with DSH's bundled Node runtime:
 *   $node = "$env:USERPROFILE\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe"
 *   & $node tools/repair_dsh_session.mjs --verify "<session-dir>\session.v4.jsonl.zstd"
 *   & $node tools/repair_dsh_session.mjs --find-repeats "<session-dir>\session.v4.jsonl.zstd"
 *   & $node tools/repair_dsh_session.mjs --rollback-seq 1200 "<session-dir>\session.v4.jsonl.zstd"
 *   & $node tools/repair_dsh_session.mjs --repair-frames "<session-dir>\session.v4.jsonl.zstd"
 *   & $node tools/repair_dsh_session.mjs --strip-images "<session-dir>\session.v4.jsonl.zstd"
 *
 * IMPORTANT:
 *   1. ALWAYS fully exit DSH (including system tray) before modifying any session file!
 *   2. NEVER delete storages\session_projcache\sessions\<id>.json during --repair-frames / --strip-images.
 *      Only after --rollback-seq (when final seq shrinks) should you back up & remove stale projcache
 *      so DSH cleanly refolds sidebar metadata.
 *   3. DSH read invariant (assertZstdHeaderFrame): frame #0 MUST contain EXACTLY 1 header line.
 */
import fs from 'node:fs'
import path from 'node:path'
import zlib from 'node:zlib'
import { fileURLToPath } from 'node:url'

export const ZSTD_MAGIC_LE = 0xfd2fb528
export const ZSTD_MAGIC_BUF = Buffer.from([0x28, 0xb5, 0x2f, 0xfd])
export const DEFAULT_CHUNK_SIZE = 200
export const OFFLINE_IMAGE_PLACEHOLDER =
  '[离线修复已剥离历史不兼容图片块（image_url/裸image），避免切换纯文本或 DeepSeek 模型报错]'

/**
 * RFC 8878 Zstandard frame boundary scanner.
 * Scans true frame headers & block sizes instead of naive magic-byte indexOf(),
 * preventing false splits if compressed payload happens to contain 28 B5 2F FD.
 */
export function scanZstdFrames(buffer, { allowTornTail = false } = {}) {
  const ranges = []
  let skippableCount = 0
  let o = 0
  let tornTailBytes = 0

  while (o < buffer.length) {
    const start = o
    try {
      if (o + 5 > buffer.length) throw new Error(`truncated frame header @${o}`)
      const magic = buffer.readUInt32LE(o)
      if (magic >= 0x184d2a50 && magic <= 0x184d2a5f) {
        if (o + 8 > buffer.length) throw new Error(`truncated skippable frame @${o}`)
        const skipSize = buffer.readUInt32LE(o + 4)
        o += 8 + skipSize
        if (o > buffer.length) throw new Error(`skippable frame overflows buffer @${start}`)
        skippableCount += 1
        continue
      }
      if (magic !== ZSTD_MAGIC_LE) {
        throw new Error(`bad zstd magic 0x${magic.toString(16)} @${o}`)
      }
      o += 4
      const d = buffer.readUInt8(o)
      o += 1
      if ((d & 0x18) !== 0) throw new Error(`reserved frame descriptor bit set @${start}`)
      const fcsFlag = d >>> 6
      const singleSeg = (d & 0x20) !== 0
      const hasChecksum = (d & 0x04) !== 0
      const dictFlag = d & 3

      const windowBytes = singleSeg ? 0 : 1
      const dictBytes = dictFlag === 3 ? 4 : dictFlag
      const fcsBytes = fcsFlag === 0 ? (singleSeg ? 1 : 0) : 1 << fcsFlag
      o += windowBytes + dictBytes + fcsBytes
      if (o > buffer.length) throw new Error(`header extends past EOF @${start}`)

      for (;;) {
        if (o + 3 > buffer.length) throw new Error(`truncated block header @${o}`)
        const h = buffer.readUIntLE(o, 3)
        o += 3
        const isLast = (h & 1) !== 0
        const blockType = (h >>> 1) & 3
        const blockSize = h >>> 3
        if (blockType === 3) throw new Error(`reserved block type @${o - 3}`)
        const payloadBytes = blockType === 1 ? 1 : blockSize
        o += payloadBytes
        if (o > buffer.length) throw new Error(`block extends past EOF @${start}`)
        if (isLast) break
      }

      if (hasChecksum) {
        o += 4
        if (o > buffer.length) throw new Error(`checksum extends past EOF @${start}`)
      }
      ranges.push([start, o])
    } catch (err) {
      if (allowTornTail && ranges.length > 0) {
        tornTailBytes = buffer.length - start
        break
      }
      throw err
    }
  }

  return { ranges, skippableCount, tornTailBytes }
}

function ensureZstdSupport() {
  if (typeof zlib.zstdDecompressSync !== 'function' || typeof zlib.zstdCompressSync !== 'function') {
    throw new Error(
      '当前 Node.js 不支持 zlib.zstdCompressSync/zstdDecompressSync（需要 Node >= 24 或使用 DSH 自带 node.exe）',
    )
  }
}

export function isPoisonedImageBlock(blk) {
  if (!blk || typeof blk !== 'object' || Array.isArray(blk)) return false
  const t = String(blk.type || '').toLowerCase()
  if (t === 'image_url' || t === 'input_image') return true
  if (t === 'image') {
    const hasAttId = Boolean(
      blk.attachment &&
        typeof blk.attachment.attachmentId === 'string' &&
        blk.attachment.attachmentId.trim() !== '',
    )
    return !hasAttId
  }
  return false
}

/**
 * Structurally replaces poisoned image blocks (image_url / input_image / bare image without attachmentId)
 * inside content arrays of parsed JSONL session events (e.g. agent/inbox/spliced, user/message, tool_result).
 * Never runs raw regex/string replacement on text fields, so code snippets discussing data:image/ stay intact.
 */
export function stripPoisonedImageBlocksFromRecord(record, { placeholder = OFFLINE_IMAGE_PLACEHOLDER } = {}) {
  let replaced = 0

  function walk(node, inContentArray = false) {
    if (!node || typeof node !== 'object') return node
    if (Array.isArray(node)) {
      let arrChanged = false
      const nextArr = node.map((item) => {
        if (inContentArray && isPoisonedImageBlock(item)) {
          replaced += 1
          arrChanged = true
          return { type: 'text', text: placeholder }
        }
        const walked = walk(item, false)
        if (walked !== item) arrChanged = true
        return walked
      })
      return arrChanged ? nextArr : node
    }

    let objChanged = false
    const nextObj = { ...node }
    for (const key of Object.keys(node)) {
      const val = node[key]
      if (!val || typeof val !== 'object') continue
      const isContentKey = key === 'content' && Array.isArray(val)
      const walked = walk(val, isContentKey)
      if (walked !== val) {
        nextObj[key] = walked
        objChanged = true
      }
    }
    return objChanged ? nextObj : node
  }

  const nextRecord = walk(record, false)
  return { record: nextRecord, replaced }
}

// ------------------------------------------------------------------ Repeat-Loop Diagnosis & Safe Rollback

function extractContentText(content) {
  if (typeof content === 'string') return content.trim()
  if (!Array.isArray(content)) return ''
  return content
    .filter((b) => b && typeof b === 'object' && (b.type === 'text' || b.type === 'output_text' || typeof b.text === 'string'))
    .map((b) => String(b.text || ''))
    .join(' ')
    .trim()
}

export function extractAssistantTextFromRecord(rec) {
  if (!rec || typeof rec !== 'object') return ''
  const rtype = String(rec.type || '').toLowerCase()
  const candidates = [
    rec.message,
    rec.payload && rec.payload.message,
    rec.data && rec.data.message,
    rec.payload,
    rec.data,
    rec,
  ]
  for (const cand of candidates) {
    if (!cand || typeof cand !== 'object') continue
    const role = String(cand.role || cand.author || '').toLowerCase()
    if (role && role !== 'assistant' && role !== 'model') continue
    const isAssistantEvent =
      role === 'assistant' ||
      role === 'model' ||
      (rtype.includes('assistant') && !rtype.includes('delta') && !rtype.includes('chunk') && !rtype.includes('tool'))
    if (!isAssistantEvent) continue
    const txt = extractContentText(cand.content) || (typeof cand.text === 'string' ? cand.text.trim() : '')
    if (txt) return txt
  }
  return ''
}

function normalizeForSimilarity(text) {
  return String(text || '')
    .toLowerCase()
    .replace(/[\s\r\n\t]+/g, '')
    .replace(/[，。！？、；：“”‘’（）()【】\[\]{}<>《》.,!?;:'"`~@#$%^&*_+=\-\\/]/g, '')
}

function buildCharNgrams(norm, n = 2) {
  const set = new Set()
  if (norm.length < n) {
    if (norm.length > 0) set.add(norm)
    return set
  }
  for (let i = 0; i <= norm.length - n; i++) {
    set.add(norm.slice(i, i + n))
  }
  return set
}

export function computeTextSimilarity(a, b) {
  const na = normalizeForSimilarity(a)
  const nb = normalizeForSimilarity(b)
  if (!na || !nb) return 0
  if (na === nb) return 1
  // Substring containment for short-vs-expanded loops
  const shorter = na.length <= nb.length ? na : nb
  const longer = na.length > nb.length ? na : nb
  if (shorter.length >= 12 && longer.includes(shorter)) {
    return Math.max(0.75, Number((shorter.length / longer.length).toFixed(4)))
  }
  const ga = buildCharNgrams(na, 2)
  const gb = buildCharNgrams(nb, 2)
  let inter = 0
  for (const g of ga) {
    if (gb.has(g)) inter += 1
  }
  const union = ga.size + gb.size - inter
  if (union <= 0) return 0
  return Number((inter / union).toFixed(4))
}

function detectInternalSelfRepeat(text) {
  const s = String(text || '').trim()
  if (s.length < 36) return false
  const segs = s
    .split(/[。！？!?\n；;]+/)
    .map((x) => normalizeForSimilarity(x))
    .filter((x) => x.length >= 8)
  if (segs.length < 3) return false
  const counts = new Map()
  for (const seg of segs) {
    const c = (counts.get(seg) || 0) + 1
    if (c >= 3) return true
    counts.set(seg, c)
  }
  return false
}

export function isCleanBoundaryRecord(rec) {
  if (!rec || typeof rec !== 'object') return false
  const t = String(rec.type || '').toLowerCase()
  return (
    t === 'turn/end' ||
    t.endsWith('/turn/end') ||
    t === 'step/end' ||
    t.endsWith('/step/end') ||
    t === 'session/header' ||
    t.endsWith('/header')
  )
}

/**
 * Scans session records to pinpoint where an assistant model started repeating itself ("复读机"),
 * returning flagged turns and the last clean `turn/end` seq right before the repeat loop began.
 */
export function findRepeatingTurns(records, { threshold = 0.55, window = 4, minChars = 12 } = {}) {
  const thr = Math.max(0.2, Math.min(0.99, Number(threshold) || 0.55))
  const win = Math.max(1, Math.min(12, Number(window) || 4))
  const minLen = Math.max(4, Number(minChars) || 12)

  const assistantTurns = []
  const cleanTurnEnds = []
  let lastCleanTurnEndSeq = null

  for (let i = 0; i < records.length; i++) {
    const rec = records[i]
    const rtype = String(rec?.type || '').toLowerCase()
    const seq = typeof rec?.seq === 'number' ? rec.seq : null

    if (rtype === 'turn/end' || rtype.endsWith('/turn/end') || rtype === 'step/end' || rtype.endsWith('/step/end')) {
      if (seq !== null) {
        lastCleanTurnEndSeq = seq
        cleanTurnEnds.push({ index: i, seq, type: rec.type })
      }
      continue
    }

    const txt = extractAssistantTextFromRecord(rec)
    if (!txt) continue
    const norm = normalizeForSimilarity(txt)
    if (norm.length < minLen) continue

    assistantTurns.push({
      turnIndex: assistantTurns.length + 1,
      recordIndex: i,
      seq,
      type: rec.type || 'unknown',
      text: txt,
      preview: txt.replace(/\s+/g, ' ').slice(0, 72),
      prevCleanTurnEndSeq: lastCleanTurnEndSeq,
    })
  }

  const repeatEvents = []
  for (let i = 0; i < assistantTurns.length; i++) {
    const cur = assistantTurns[i]
    let bestSim = 0
    let matchedTurn = null
    const startIdx = Math.max(0, i - win)
    for (let j = startIdx; j < i; j++) {
      const prev = assistantTurns[j]
      const sim = computeTextSimilarity(cur.text, prev.text)
      if (sim > bestSim) {
        bestSim = sim
        matchedTurn = prev
      }
    }
    const internalLoop = detectInternalSelfRepeat(cur.text)
    if (bestSim >= thr || internalLoop) {
      repeatEvents.push({
        turnIndex: cur.turnIndex,
        seq: cur.seq,
        similarity: bestSim,
        matchedTurnIndex: matchedTurn ? matchedTurn.turnIndex : null,
        matchedSeq: matchedTurn ? matchedTurn.seq : null,
        internalLoop,
        prevCleanTurnEndSeq: cur.prevCleanTurnEndSeq,
        preview: cur.preview,
      })
    }
  }

  const firstRepeat = repeatEvents.length ? repeatEvents[0] : null
  // Recommend rolling back to the clean turn/end right BEFORE the earliest offending repeat
  let recommendedRollbackSeq = null
  if (firstRepeat) {
    if (firstRepeat.prevCleanTurnEndSeq !== null) {
      recommendedRollbackSeq = firstRepeat.prevCleanTurnEndSeq
    } else if (firstRepeat.matchedSeq !== null) {
      recommendedRollbackSeq = firstRepeat.matchedSeq
    }
  }

  return {
    assistantCount: assistantTurns.length,
    threshold: thr,
    window: win,
    repeatCount: repeatEvents.length,
    firstRepeatSeq: firstRepeat ? firstRepeat.seq : null,
    recommendedRollbackSeq,
    repeatEvents,
    recentCleanTurnEnds: cleanTurnEnds.slice(-10),
  }
}

/**
 * Truncates session JSONL lines to `seq <= targetSeq`, automatically snapping backward to the
 * nearest clean `turn/end` (or `step/end` / `session/header`) boundary unless `exactSeq: true`.
 */
export function rollbackRecordsToSeq(lines, records, targetSeq, { exactSeq = false } = {}) {
  const reqSeq = Number(targetSeq)
  if (!Number.isFinite(reqSeq) || reqSeq < 0) {
    throw new Error(`Invalid rollback seq: ${targetSeq}`)
  }
  if (!Array.isArray(lines) || !Array.isArray(records) || lines.length !== records.length || lines.length === 0) {
    throw new Error('lines and records must be non-empty arrays of equal length')
  }

  // Find last index with seq <= reqSeq (always keep index 0 header)
  let cutIdx = 0
  for (let i = 1; i < records.length; i++) {
    const s = records[i]?.seq
    if (typeof s === 'number') {
      if (s <= reqSeq) cutIdx = i
      else break
    } else {
      // Event without seq belongs to the preceding seq group
      cutIdx = i
    }
  }

  let snappedToCleanBoundary = false
  if (!exactSeq && cutIdx > 0 && !isCleanBoundaryRecord(records[cutIdx])) {
    // Prefer snapping back to nearest `turn/end`, then `step/end`, then header (index 0)
    let turnEndIdx = -1
    let stepEndIdx = -1
    for (let i = cutIdx; i >= 1; i--) {
      const t = String(records[i]?.type || '').toLowerCase()
      if (t === 'turn/end' || t.endsWith('/turn/end')) {
        turnEndIdx = i
        break
      }
      if (stepEndIdx === -1 && (t === 'step/end' || t.endsWith('/step/end'))) {
        stepEndIdx = i
      }
    }
    // Only snap when a real turn/end or step/end exists; NEVER silently wipe the entire session to header index 0!
    const nextCut = turnEndIdx !== -1 ? turnEndIdx : stepEndIdx !== -1 ? stepEndIdx : cutIdx
    if (nextCut !== cutIdx) {
      cutIdx = nextCut
      snappedToCleanBoundary = true
    }
  }

  const keptLines = lines.slice(0, cutIdx + 1)
  const lastRec = records[cutIdx]
  return {
    keptLines,
    keptCount: keptLines.length,
    removedCount: lines.length - keptLines.length,
    requestedSeq: reqSeq,
    appliedSeq: typeof lastRec?.seq === 'number' ? lastRec.seq : 0,
    snappedToCleanBoundary,
    cleanBoundary: isCleanBoundaryRecord(lastRec),
    lastKeptType: lastRec?.type ?? null,
    lastKeptSeq: typeof lastRec?.seq === 'number' ? lastRec.seq : null,
  }
}

export function decodeSessionFrames(rawBuffer, { allowTornTail = false } = {}) {
  ensureZstdSupport()
  const { ranges, tornTailBytes } = scanZstdFrames(rawBuffer, { allowTornTail })
  if (ranges.length === 0) {
    throw new Error('No valid Zstandard frames found in file')
  }

  const frameTexts = []
  for (let i = 0; i < ranges.length; i++) {
    const [s, e] = ranges[i]
    const plain = zlib.zstdDecompressSync(rawBuffer.subarray(s, e))
    const text = plain.toString('utf8')
    if (plain.length === 0 || plain[plain.length - 1] !== 0x0a) {
      throw new Error(`Frame #${i} does not end on a complete JSONL newline boundary`)
    }
    frameTexts.push({ index: i, plainLength: plain.length, text, newlineIdx: plain.indexOf(0x0a) })
  }

  const first = frameTexts[0]
  const firstFrameHeaderValid = first.plainLength > 0 && first.newlineIdx === first.plainLength - 1
  const firstFrameLines = first.text.split('\n').filter(Boolean).length

  const allText = frameTexts.map((f) => f.text).join('')
  const rawLines = allText.split('\n')
  if (rawLines.length > 0 && rawLines[rawLines.length - 1] === '') rawLines.pop()

  const records = []
  const badLines = []
  let poisonedBlocks = 0
  const poisonedByType = {}

  for (let i = 0; i < rawLines.length; i++) {
    try {
      const parsed = JSON.parse(rawLines[i])
      records.push(parsed)
      const check = stripPoisonedImageBlocksFromRecord(parsed)
      if (check.replaced > 0) {
        poisonedBlocks += check.replaced
        const etype = String(parsed?.type || 'unknown')
        poisonedByType[etype] = (poisonedByType[etype] || 0) + check.replaced
      }
    } catch (err) {
      badLines.push({ line: i + 1, error: String(err?.message || err) })
    }
  }

  const lastRec = records.length ? records[records.length - 1] : null
  return {
    frameCount: ranges.length,
    tornTailBytes,
    firstFrameLines,
    firstFrameHeaderValid,
    lineCount: rawLines.length,
    lines: rawLines,
    records,
    badLines,
    poisonedBlocks,
    poisonedByType,
    lastType: lastRec?.type ?? null,
    lastSeq: lastRec?.seq ?? null,
  }
}

export function repackSessionLines(lines, { chunkSize = DEFAULT_CHUNK_SIZE } = {}) {
  ensureZstdSupport()
  if (!Array.isArray(lines) || lines.length === 0) {
    throw new Error('Cannot repack empty session lines')
  }
  const opt = { params: { [zlib.constants.ZSTD_c_checksumFlag]: 1 } }
  const frames = [zlib.zstdCompressSync(Buffer.from(lines[0] + '\n', 'utf8'), opt)]
  const step = Math.max(1, Number(chunkSize) || DEFAULT_CHUNK_SIZE)
  for (let i = 1; i < lines.length; i += step) {
    const body = lines.slice(i, i + step).join('\n') + '\n'
    frames.push(zlib.zstdCompressSync(Buffer.from(body, 'utf8'), opt))
  }
  const out = Buffer.concat(frames)

  // Strict post-pack self-check aligned with DSH's assertZstdHeaderFrame & scanZstdFrames
  const { ranges, tornTailBytes } = scanZstdFrames(out, { allowTornTail: false })
  if (tornTailBytes !== 0 || ranges.length !== frames.length) {
    throw new Error(`Self-check failed: frame scan mismatch (${ranges.length} vs ${frames.length})`)
  }
  const firstPlain = zlib.zstdDecompressSync(out.subarray(ranges[0][0], ranges[0][1]))
  if (firstPlain.length === 0 || firstPlain.indexOf(0x0a) !== firstPlain.length - 1) {
    throw new Error('Self-check failed: first frame is not strictly 1 header line')
  }
  const rebuiltText = ranges
    .map(([s, e]) => zlib.zstdDecompressSync(out.subarray(s, e)).toString('utf8'))
    .join('')
  const rebuiltLines = rebuiltText.split('\n')
  if (rebuiltLines.length > 0 && rebuiltLines[rebuiltLines.length - 1] === '') rebuiltLines.pop()
  if (rebuiltLines.length !== lines.length || rebuiltLines.join('\n') !== lines.join('\n')) {
    throw new Error('Self-check failed: round-trip content mismatch')
  }

  return {
    buffer: out,
    frameCount: ranges.length,
    lineCount: lines.length,
    firstFrameHeaderValid: true,
  }
}

export function parseCliArgs(argv) {
  const args = Array.isArray(argv) ? argv.slice(2) : []
  const opts = {
    help: false,
    mode: 'verify',
    modeSpecified: false,
    filePath: '',
    outPath: '',
    chunkSize: DEFAULT_CHUNK_SIZE,
    write: false,
    explicitDryRun: false,
    force: false,
    allowTornTail: false,
    rollbackSeq: null,
    exactSeq: false,
    repeatThreshold: 0.55,
    repeatWindow: 4,
  }

  if (!args.length) {
    opts.help = true
    return opts
  }

  function requireValue(flag, idx) {
    if (idx + 1 >= args.length || args[idx + 1].startsWith('-')) {
      throw new Error(`参数 ${flag} 缺少必需的值`)
    }
    return args[idx + 1]
  }

  for (let i = 0; i < args.length; i++) {
    const a = args[i]
    if (a === '-h' || a === '--help') {
      opts.help = true
      return opts
    } else if (a === '--verify') {
      opts.mode = 'verify'
      opts.modeSpecified = true
    } else if (a === '--find-repeats') {
      opts.mode = 'find-repeats'
      opts.modeSpecified = true
    } else if (a === '--rollback-seq') {
      const raw = requireValue(a, i)
      i += 1
      const num = Number(raw)
      if (!Number.isFinite(num) || num < 0 || !Number.isInteger(num)) {
        throw new Error(`--rollback-seq 必须是非负整数，收到：${raw}`)
      }
      opts.mode = 'rollback-seq'
      opts.modeSpecified = true
      opts.rollbackSeq = num
    } else if (a === '--repair-frames') {
      opts.mode = 'repair-frames'
      opts.modeSpecified = true
    } else if (a === '--strip-images') {
      opts.mode = 'strip-images'
      opts.modeSpecified = true
    } else if (a === '--write') {
      opts.write = true
    } else if (a === '--dry-run') {
      opts.explicitDryRun = true
    } else if (a === '--force') {
      opts.force = true
    } else if (a === '--exact-seq') {
      opts.exactSeq = true
    } else if (a === '--allow-torn-tail') {
      opts.allowTornTail = true
    } else if (a === '--threshold') {
      const raw = requireValue(a, i)
      i += 1
      const num = Number(raw)
      if (!Number.isFinite(num) || num <= 0 || num > 1) {
        throw new Error(`--threshold 必须在 (0, 1] 范围内，收到：${raw}`)
      }
      opts.repeatThreshold = num
    } else if (a === '--window') {
      const raw = requireValue(a, i)
      i += 1
      const num = Number(raw)
      if (!Number.isFinite(num) || num < 1 || !Number.isInteger(num)) {
        throw new Error(`--window 必须是正整数，收到：${raw}`)
      }
      opts.repeatWindow = num
    } else if (a === '--chunk') {
      const raw = requireValue(a, i)
      i += 1
      const num = Number(raw)
      if (!Number.isFinite(num) || num < 1 || !Number.isInteger(num)) {
        throw new Error(`--chunk 必须是正整数，收到：${raw}`)
      }
      opts.chunkSize = num
    } else if (a === '--out') {
      opts.outPath = requireValue(a, i)
      i += 1
    } else if (a.startsWith('-')) {
      throw new Error(`未知参数：${a}（请运行 --help 查看支持的参数；所有修改模式默认仅试跑，加 --write 才落盘）`)
    } else {
      if (opts.filePath) {
        throw new Error(`只接受一个会话文件路径，发现多余位置参数：${a}`)
      }
      opts.filePath = a
    }
  }

  if (opts.write && opts.explicitDryRun) {
    throw new Error('参数冲突：不能同时指定 --write 和 --dry-run')
  }
  return opts
}

function printHelp() {
  console.log(`OmniVision Companion — DSH 离线会话日志体检、复读机回滚与修复工具 (v0.17.10)

安全规则：
  * 所有修改模式默认【仅试跑不写盘】，必须显式加 --write 才会写入磁盘；
  * 未知参数（如拼错的 --dryrun）直接报错退出，绝不静默忽略；
  * 写入任何已存在目标文件（含 --out 指向原文件）前，一律强制先备份；
  * 默认拦截会清空整段会话（仅剩头记录或 seq=0）的回滚，需显式加 --force 才允许。

用法（请使用 Node >= 24 或 DSH 自带 node.exe，写盘前务必完全退出 DSH 含系统托盘）：
  node tools/repair_dsh_session.mjs --verify <session.v4.jsonl.zstd>
  node tools/repair_dsh_session.mjs --find-repeats <session.v4.jsonl.zstd> [--threshold 0.55] [--window 4]
  node tools/repair_dsh_session.mjs --rollback-seq <N> <session.v4.jsonl.zstd> [--write] [--out <path>] [--force]
  node tools/repair_dsh_session.mjs --repair-frames <session.v4.jsonl.zstd> [--write] [--out <path>]
  node tools/repair_dsh_session.mjs --strip-images <session.v4.jsonl.zstd> [--write] [--out <path>]

选项：
  --write             显式允许落盘写入（不传则默认只试跑自检，绝不改文件）
  --dry-run           显式声明试跑（与默认一致，不能与 --write 同时传入）
  --force             允许执行会清空整段会话的高危回滚（例如 --rollback-seq 0）
  --exact-seq         --rollback-seq 时关闭自动对齐 turn/end（不推荐）
  --threshold <0..1>  --find-repeats 相似度阈值（默认 0.55）
  --window <K>        --find-repeats 对比前 K 轮助手回复（默认 4）
  --chunk <N>         后续每帧条数（默认 200）
  --allow-torn-tail   允许跳过尾部截断残帧（将醒目告警丢弃字节数）
  --out <path>        输出到指定文件（目标已存在时同样强制先备份）
`)
}

export function runCli(argv) {
  let opts
  try {
    opts = parseCliArgs(argv)
  } catch (err) {
    console.error(`[错误] ${err?.message || err}`)
    return 1
  }

  if (opts.help) {
    printHelp()
    return 0
  }

  const { mode, filePath, outPath, chunkSize, write, force, allowTornTail, rollbackSeq, exactSeq, repeatThreshold, repeatWindow } = opts

  if (!filePath || !fs.existsSync(filePath)) {
    console.error(`[错误] 找不到会话日志文件：${filePath || '(未指定)'}`)
    return 1
  }

  const statBefore = fs.statSync(filePath)
  const raw = fs.readFileSync(filePath)
  const info = decodeSessionFrames(raw, { allowTornTail })
  console.log(
    JSON.stringify(
      {
        file: path.resolve(filePath),
        bytes: raw.length,
        frameCount: info.frameCount,
        tornTailBytes: info.tornTailBytes,
        firstFrameLines: info.firstFrameLines,
        firstFrameHeaderValid: info.firstFrameHeaderValid,
        lineCount: info.lineCount,
        badLines: info.badLines.length,
        poisonedBlocks: info.poisonedBlocks,
        poisonedByType: info.poisonedByType,
        lastType: info.lastType,
        lastSeq: info.lastSeq,
      },
      null,
      2,
    ),
  )

  if (info.tornTailBytes > 0) {
    console.warn(
      `⚠ 警告：检测到尾部截断残帧，已丢弃尾部 ${info.tornTailBytes} 字节（约 1~${chunkSize} 条未完整落盘的末尾记录可能永久丢失；当前恢复完整记录 ${info.lineCount} 行）。`,
    )
  }

  if (info.badLines.length > 0) {
    console.error(`[中止] 检测到 ${info.badLines.length} 行损坏 JSON，请先人工修复后再重打包：`, info.badLines.slice(0, 5))
    return 2
  }

  if (mode === 'verify') {
    if (!info.firstFrameHeaderValid) {
      console.log('⚠ 首帧不是单行头记录（侧栏可能会隐藏该会话），建议停机执行 --repair-frames --write。')
    }
    if (info.poisonedBlocks > 0) {
      console.log(`⚠ 发现 ${info.poisonedBlocks} 个不兼容毒图片块，建议归档开新会话，或停机执行 --strip-images --write。`)
    }
    if (info.firstFrameHeaderValid && info.poisonedBlocks === 0 && info.tornTailBytes === 0) {
      console.log('✅ 会话帧结构与内容块均健康。')
    }
    return 0
  }

  if (mode === 'find-repeats') {
    const rep = findRepeatingTurns(info.records, { threshold: repeatThreshold, window: repeatWindow })
    console.log(JSON.stringify(rep, null, 2))
    if (rep.repeatCount === 0) {
      console.log(`✅ 扫描 ${rep.assistantCount} 轮助手回复（阈值 ${rep.threshold}），未检测到明显复读循环。`)
    } else {
      console.log(
        `⚠ 检测到 ${rep.repeatCount} 轮疑似复读（首次出现于 seq=${rep.firstRepeatSeq}）。` +
          (rep.recommendedRollbackSeq !== null
            ? `\n建议先停机试跑（默认不写盘）：node tools/repair_dsh_session.mjs --rollback-seq ${rep.recommendedRollbackSeq} "${filePath}"\n确认无误后追加 --write 正式落盘。`
            : ''),
      )
    }
    return 0
  }

  let targetLines = info.lines
  let bakSuffix = '.before-frame-repair'
  let didRollback = false
  let droppedLines = 0

  if (mode === 'strip-images') {
    bakSuffix = '.before-image-strip'
    let strippedCount = 0
    targetLines = info.records.map((rec) => {
      const r = stripPoisonedImageBlocksFromRecord(rec)
      strippedCount += r.replaced
      return JSON.stringify(r.record)
    })
    console.log(`结构化剥离毒图片块：${strippedCount} 个（跳过正文纯文本与代码示例）｜丢弃行数：0 行`)
    if (strippedCount === 0) {
      console.log('[无改动跳过] 未检测到可剥离的不兼容图片块（0 块改动），不重写文件。')
      return 0
    }
  } else if (mode === 'rollback-seq') {
    bakSuffix = '.before-rollback'
    didRollback = true
    const rb = rollbackRecordsToSeq(info.lines, info.records, rollbackSeq, { exactSeq })
    droppedLines = rb.removedCount
    // Guard against wiping the entire conversation down to header-only!
    if ((rollbackSeq <= 0 || rb.keptCount <= 1) && info.lineCount > 1 && !force) {
      console.error(
        `[安全拦截] 回滚目标 seq=${rb.requestedSeq}（实际落点 seq=${rb.appliedSeq}）会清空整段会话（仅剩 1 行头记录，将丢弃全部 ${rb.removedCount} 行对话）；操作已中止。若确需清空请显式追加 --force。`,
      )
      return 3
    }
    targetLines = rb.keptLines
    console.log(
      `回滚截断：请求 seq<=${rb.requestedSeq} → 实际落点 seq=${rb.appliedSeq}（type=${rb.lastKeptType}，cleanBoundary=${rb.cleanBoundary}${rb.snappedToCleanBoundary ? '，已自动向前回退对齐 turn/end' : ''}）｜保留 ${rb.keptCount}/${info.lineCount} 行｜丢弃行数：${rb.removedCount} 行`,
    )
    if (!rb.cleanBoundary) {
      console.warn('⚠ 警告：当前截断点不在 turn/end 边界，可能残留未配对事件。')
    }
  } else {
    console.log(`重打包帧结构｜保留 ${info.lineCount} 行｜丢弃行数：0 行`)
  }

  const packed = repackSessionLines(targetLines, { chunkSize })
  console.log(
    `自检通过：重打包 ${packed.frameCount} 帧｜首帧单行=${packed.firstFrameHeaderValid}｜保留记录=${packed.lineCount} 行｜丢弃行数=${droppedLines} 行${info.tornTailBytes > 0 ? `｜⚠ 另丢弃尾部损坏残帧 ${info.tornTailBytes} 字节` : ''}｜体积=${packed.buffer.length} bytes`,
  )

  if (!write) {
    console.log('[试跑模式] 未写入磁盘（默认只试跑）；确认以上统计与丢弃行数无误后，请显式追加 --write 才会落盘。')
    return 0
  }

  const dest = outPath ? path.resolve(outPath) : path.resolve(filePath)
  // TOCTOU concurrent-write guard: re-stat source file right before writing!
  const statNow = fs.statSync(filePath)
  if (statNow.size !== statBefore.size || statNow.mtimeMs !== statBefore.mtimeMs) {
    console.error(
      `[安全中止] 目标会话文件在读取后发生了变化（读取时 size=${statBefore.size}/mtime=${statBefore.mtimeMs}，当前 size=${statNow.size}/mtime=${statNow.mtimeMs}），可能 DSH 仍在运行追加写入；已中止写盘以防损坏！请完全退出 DSH（含系统托盘）后重试。`,
    )
    return 4
  }
  // ALWAYS back up before overwriting ANY existing destination file (including --out pointing to original file!)
  if (fs.existsSync(dest)) {
    const baseBak = dest + bakSuffix
    const bakPath = fs.existsSync(baseBak) ? `${baseBak}.${Date.now()}` : baseBak
    fs.copyFileSync(dest, bakPath)
    if (!fs.existsSync(bakPath)) {
      throw new Error(`备份校验失败：未能创建备份文件 ${bakPath}`)
    }
    console.log(`已备份将被覆盖的文件：${bakPath}`)
  }

  fs.writeFileSync(dest, packed.buffer)
  console.log(`✅ 已写入修复后的会话文件：${dest}（保留 ${packed.lineCount} 行，丢弃 ${droppedLines} 行${info.tornTailBytes > 0 ? ` + 尾部残帧 ${info.tornTailBytes} 字节` : ''}）`)
  if (didRollback) {
    console.log(
      '提示（重要）：由于回滚后末条 seq 变小，若重启后侧栏摘要未更新，请先备份再删除对应的 storages\\session_projcache\\sessions\\<id>.json 让 DSH 重新折叠投影。',
    )
  } else {
    console.log('提示：请勿删除 storages\\session_projcache\\sessions\\<id>.json；确认 DSH 已彻底退出后再重新启动即可。')
  }
  return 0
}

const isMain = (() => {
  if (!process.argv[1]) return false
  const a = path.resolve(process.argv[1])
  const b = fileURLToPath(import.meta.url)
  return process.platform === 'win32' ? a.toLowerCase() === b.toLowerCase() : a === b
})()
if (isMain) {
  try {
    process.exitCode = runCli(process.argv)
  } catch (err) {
    console.error('[失败]', err?.message || err)
    process.exitCode = 1
  }
}
