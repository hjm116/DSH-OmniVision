import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import zlib from 'node:zlib'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { dirname, join } from 'node:path'

const here = dirname(fileURLToPath(import.meta.url))
const repo = join(here, '..')

const hostMod = await import(pathToFileURL(join(repo, 'plugin', 'host.js')).href)
assert.equal(hostMod.name, 'omnivision')
assert.equal(typeof hostMod.apply, 'function')
assert.equal(typeof hostMod.createPreStepHandler, 'function')
assert.equal(typeof hostMod.resolveModelSupportsImage, 'function')
assert.equal(typeof hostMod.buildSidecarSpawnArgs, 'function')
assert.equal(hostMod.isSilentReply('[SILENT]'), true)
assert.equal(hostMod.isSilentReply('  [silent]  '), true)
assert.equal(hostMod.isSilentReply('哈哈这波太秀了'), false)

// 1. Verify performance profile & allowCloud are passed properly to sidecar spawn args
for (const prof of ['energy', 'standard', 'performance']) {
  const argsNoCloud = hostMod.buildSidecarSpawnArgs({ dataDir: '/tmp/d', runtime: { profile: prof, allowCloud: false } })
  const idx = argsNoCloud.indexOf('--profile')
  assert.ok(idx >= 0 && argsNoCloud[idx + 1] === prof, `Expected --profile ${prof}`)
  assert.equal(argsNoCloud.includes('--allow-cloud'), false, 'allowCloud=false must NOT pass --allow-cloud')

  const argsWithCloud = hostMod.buildSidecarSpawnArgs({ dataDir: '/tmp/d', runtime: { profile: prof, allowCloud: true } })
  assert.equal(argsWithCloud.includes('--allow-cloud'), true, 'allowCloud=true MUST pass --allow-cloud')
}

// 2. Wrapped DSH entries[].message extraction
const wrappedSess = {
  store: {
    records: [
      { id: 'e1', type: 'message', message: { role: 'user', content: [{ type: 'text', text: 'hi' }] } },
      { id: 'e2', type: 'message', message: { role: 'assistant', content: [{ type: 'text', text: '你好呀！这集超好看' }] } },
    ],
  },
}
const lastA = hostMod.extractLastAssistantFromSession(wrappedSess)
assert.equal(lastA?.id, 'e2')
assert.equal(lastA?.text, '你好呀！这集超好看')

// 3. Model image capability via llm.resolveModelInfo(provider, model, signal) (T3 policy!)
//    Unknown (missing service / error / undefined inputModalities) -> KEEP user's valid attachment image!
//    Only explicit inputModalities array WITHOUT 'image' -> downgrade!
const mockLlm = {
  async resolveModelInfo(provider, model, _signal) {
    if (provider === 'ds' && model === 'vision-1') return { inputModalities: ['text', 'image'] }
    if (provider === 'ds' && model === 'text-1') return { inputModalities: ['text'] }
    if (provider === 'ds' && model === 'undef-1') return { provider: 'ds', id: 'undef-1', name: 'undef-1' }
    throw new Error('resolve boom')
  },
}
assert.equal((await hostMod.resolveModelSupportsImage(() => mockLlm, { provider: 'ds', model: 'vision-1' })).supportsImage, true)
assert.equal((await hostMod.resolveModelSupportsImage(() => mockLlm, { provider: 'ds', model: 'text-1' })).supportsImage, false)
assert.equal((await hostMod.resolveModelSupportsImage(() => mockLlm, { provider: 'ds', model: 'undef-1' })).supportsImage, true)
assert.equal((await hostMod.resolveModelSupportsImage(() => mockLlm, { provider: 'ds', model: 'err-1' })).supportsImage, true)
assert.equal((await hostMod.resolveModelSupportsImage(() => null, { provider: 'ds', model: 'vision-1' })).supportsImage, true)

// 4. Attachment registration: must NOT blindly call unknown/unverified methods (e.g. saveImages)
let guessedCalled = false
const mockAttSvc = {
  async saveImages() {
    guessedCalled = true
    return { attachmentId: 'should-not-be-called' }
  },
}
const regRes = await hostMod.registerDshImageAttachment([mockAttSvc], '/tmp/frame.jpg', Buffer.from('jpgbytes'))
assert.equal(regRes.ok, false)
assert.equal(regRes.unverified, true)
assert.equal(guessedCalled, false, 'Must not guess unverified saveImages signature')

// 5. Official DSH 0.2.2-rc.5 waterfall hook: agent/pre-step (payload, next) => Promise<PreStepDecision>
const frozenPoisonUser = Object.freeze({
  id: 'm1',
  role: 'user',
  content: Object.freeze([
    Object.freeze({ type: 'image_url', image_url: { url: 'data:image/jpeg;base64,POISON_1' } }),
    Object.freeze({ type: 'image', data: 'BARE_IMAGE_WITHOUT_ATTACHMENT' }),
    Object.freeze({ type: 'image', attachment: { attachmentId: 'att_valid_01' } }),
    Object.freeze({ type: 'text', text: '看这帧' }),
  ]),
})
const validAttachOnlyUser = Object.freeze({
  id: 'm_valid',
  role: 'user',
  content: Object.freeze([
    Object.freeze({ type: 'text', text: '看这张' }),
    Object.freeze({ type: 'image', attachment: { attachmentId: 'att_user_01' } }),
  ]),
})
const rolelessUserMsg = Object.freeze({
  id: 'm_norole',
  content: Object.freeze([
    Object.freeze({ type: 'image_url', image_url: { url: 'data:image/jpeg;base64,POISON_NOROLE' } }),
    Object.freeze({ type: 'text', text: '无role消息' }),
  ]),
})

const mainWarns = []
const mainDisposers = []
const logObj = { info() {}, warn(msg) { mainWarns.push(String(msg)) }, error() {}, debug() {} }
const registeredListeners = new Map()
const registeredTools = new Map()
let activeLlmService = mockLlm
const fakeCtx = {
  logger: Object.assign(() => logObj, logObj),
  effect(fn) {
    const dispose = fn()
    if (typeof dispose === 'function') mainDisposers.push(dispose)
    return dispose
  },
  on(evName, listener) {
    registeredListeners.set(evName, listener)
    return () => registeredListeners.delete(evName)
  },
  inject(deps, cb) {
    if (deps.includes('tools')) {
      cb({ tools: { register(t) { registeredTools.set(t.name, t) } } })
    }
  },
  get(name) {
    if (name === 'llm') return activeLlmService
    return null
  },
}
let liveCloud = false
const mainTmpDataDir = fs.mkdtempSync(join(os.tmpdir(), 'omnivision-host-test-'))
hostMod.apply(fakeCtx, {
  python: '__omnivision_unit_test_missing_python__',
  dataDir: mainTmpDataDir,
  profile: 'energy',
  allowCloud: { get: () => liveCloud },
})
const preStepListener = registeredListeners.get('agent/pre-step')
assert.equal(typeof preStepListener, 'function', 'apply() MUST register agent/pre-step listener')

// 5a) kind === 'enter' with vision model: illegal blocks downgraded; valid attachment kept!
let nextCalls1 = 0
const enterVisRes = await preStepListener(
  { modelSelection: { provider: 'ds', model: 'vision-1' }, signal: new AbortController().signal },
  async () => {
    nextCalls1 += 1
    return Object.freeze({
      kind: 'enter',
      startsRequestSeries: true,
      messages: Object.freeze([frozenPoisonUser, rolelessUserMsg]),
    })
  },
)
assert.equal(nextCalls1, 1)
assert.equal(enterVisRes.kind, 'enter')
assert.equal(enterVisRes.startsRequestSeries, true)
assert.equal(enterVisRes.messages[0].content[0].type, 'text')
assert.equal(enterVisRes.messages[0].content[1].type, 'text')
assert.equal(enterVisRes.messages[0].content[2].type, 'image')
assert.equal(enterVisRes.messages[0].content[2].attachment.attachmentId, 'att_valid_01')
assert.equal(enterVisRes.messages[1].content[0].type, 'text')
assert.equal(frozenPoisonUser.content[0].type, 'image_url')

// 5b) kind === 'enter' with explicit text-only model: ALL image blocks (including valid attachment) downgraded!
const enterTxtRes = await preStepListener(
  { modelSelection: { provider: 'ds', model: 'text-1' }, signal: new AbortController().signal },
  async () => ({ kind: 'enter', messages: [validAttachOnlyUser] }),
)
assert.equal(enterTxtRes.kind, 'enter')
assert.equal(enterTxtRes.messages[0].content[1].type, 'text')

// 5c) T3: missing llm service / throw / undefined inputModalities -> KEEP user's valid attachment image!
for (const [label, llmSvc, ms] of [
  ['missing-llm', null, { provider: 'ds', model: 'vision-1' }],
  ['throw-llm', mockLlm, { provider: 'ds', model: 'err-1' }],
  ['undef-modalities', mockLlm, { provider: 'ds', model: 'undef-1' }],
]) {
  activeLlmService = llmSvc
  const resKeep = await preStepListener(
    { modelSelection: ms },
    async () => ({ kind: 'enter', messages: [validAttachOnlyUser] }),
  )
  assert.equal(resKeep.kind, 'enter', label)
  assert.equal(resKeep.messages[0].content[1].type, 'image', `${label} MUST keep valid user attachment image`)
}
activeLlmService = mockLlm

// 5d) kind === 'reject': MUST pass through untouched!
const rejectDecision = Object.freeze({ kind: 'reject' })
const rejectRes = await preStepListener(
  { modelSelection: { provider: 'ds', model: 'vision-1' } },
  async () => rejectDecision,
)
assert.equal(rejectRes, rejectDecision)

// 5e) V3e: model tool companion_game_act MUST reject reset_stop immediately!
const gameActTool = registeredTools.get('companion_game_act')
assert.ok(gameActTool, 'companion_game_act must be registered')
assert.equal(gameActTool.description.includes('reset_stop'), false, 'reset_stop must be removed from tool description')
const resetAttempt = await gameActTool.execute({ action: 'reset_stop' })
assert.equal(resetAttempt.data?.ok, false)
assert.equal(resetAttempt.data?.error, 'RESET_STOP_USER_ONLY')

// 5f) T1 static & listener check: toggling allowCloud via settings/document-updated must not throw
liveCloud = true
registeredListeners.get('settings/document-updated')?.()
liveCloud = false
registeredListeners.get('settings/document-updated')?.()

// 5g) v0.16.12 Slash command registration tests (with clean teardown):
{
  const runApplyWithDispose = (makeCtx) => {
    const disposers = []
    const ctx = makeCtx(disposers)
    hostMod.apply(ctx, { python: '__omnivision_unit_test_missing_python__', dataDir: mainTmpDataDir, profile: 'standard', allowCloud: false })
    for (const d of disposers.reverse()) {
      try { d() } catch {}
    }
  }

  // (a1) Direct commands stub
  const warnsA1 = []
  const regCallsA1 = []
  runApplyWithDispose((disposers) => {
    const logA1 = { info() {}, warn(msg) { warnsA1.push(String(msg)) }, error() {}, debug() {} }
    return {
      logger: Object.assign(() => logA1, logA1),
      effect(fn) { const d = fn(); if (typeof d === 'function') disposers.push(d); return d },
      on() { return () => {} },
      inject(deps, cb) { if (deps.includes('tools')) cb({ tools: { register() {} } }) },
      get(n) { return n === 'commands' ? { register(def) { regCallsA1.push(def); return () => {} } } : null },
    }
  })
  assert.equal(regCallsA1.length, 1, 'direct commands stub: register MUST be called exactly once')
  assert.equal(regCallsA1[0].name, 'omnivision')
  assert.equal(typeof regCallsA1[0].handler, 'function')
  assert.equal(warnsA1.filter((w) => w.includes('commands') || w.includes('/omnivision')).length, 0)

  // (a2) Optional ctx.inject(['commands'], cb) stub (simulating real DSH Cordis)
  const warnsA2 = []
  const regCallsA2 = []
  let injectCmdEffectCalled = false
  runApplyWithDispose((disposers) => {
    const logA2 = { info() {}, warn(msg) { warnsA2.push(String(msg)) }, error() {}, debug() {} }
    return {
      logger: Object.assign(() => logA2, logA2),
      effect(fn) { const d = fn(); if (typeof d === 'function') disposers.push(d); return d },
      on() { return () => {} },
      inject(deps, cb) {
        if (deps.includes('tools')) cb({ tools: { register() {} } })
        if (deps.includes('commands')) {
          cb({
            commands: { register(def) { regCallsA2.push(def); return () => {} } },
            effect(fn) { injectCmdEffectCalled = true; const d = fn(); if (typeof d === 'function') disposers.push(d); return d },
          })
        }
      },
      get() { return undefined },
    }
  })
  assert.equal(regCallsA2.length, 1, 'ctx.inject commands stub: register MUST be called exactly once')
  assert.equal(regCallsA2[0].name, 'omnivision')
  assert.equal(typeof regCallsA2[0].handler, 'function')
  assert.equal(injectCmdEffectCalled, true, 'child cmdCtx.effect should own command disposer')
  assert.equal(warnsA2.filter((w) => w.includes('commands') || w.includes('/omnivision')).length, 0)

  // (b1) No commands service -> MUST warn, NOT silent!
  const warnsB1 = []
  runApplyWithDispose((disposers) => {
    const logB1 = { info() {}, warn(msg) { warnsB1.push(String(msg)) }, error() {}, debug() {} }
    return {
      logger: Object.assign(() => logB1, logB1),
      effect(fn) { const d = fn(); if (typeof d === 'function') disposers.push(d); return d },
      on() { return () => {} },
      inject(deps, cb) { if (deps.includes('tools')) cb({ tools: { register() {} } }) },
      get() { return undefined },
    }
  })
  assert.ok(warnsB1.length >= 1, 'missing commands service MUST emit warn')
  assert.ok(warnsB1.some((w) => w.includes('commands') || w.includes('/omnivision')))

  // (b2) ctx.inject(['commands'], cb) fires with invalid commands object -> MUST warn, NOT silent!
  const warnsB3 = []
  runApplyWithDispose((disposers) => {
    const logB3 = { info() {}, warn(msg) { warnsB3.push(String(msg)) }, error() {}, debug() {} }
    return {
      logger: Object.assign(() => logB3, logB3),
      effect(fn) { const d = fn(); if (typeof d === 'function') disposers.push(d); return d },
      on() { return () => {} },
      inject(deps, cb) {
        if (deps.includes('tools')) cb({ tools: { register() {} } })
        if (deps.includes('commands')) cb({ commands: {} })
      },
      get() { return undefined },
    }
  })
  assert.ok(warnsB3.length >= 1, 'commands without register() MUST emit warn')
  assert.ok(warnsB3.some((w) => w.includes('commands') || w.includes('/omnivision')))
}

// 5h) v0.16.13 V3h eager boot failure MUST NOT break apply/pre-step AND MUST warn "急停热键不可用"
await new Promise((r) => setTimeout(r, 80))
assert.ok(
  mainWarns.some((w) => w.includes('急停热键不可用')),
  `Expected eager boot failure warning containing 急停热键不可用, got: ${mainWarns.join(' ; ')}`,
)
const vsTool = registeredTools.get('vision_status')
const vsRes = await vsTool.execute({}, {})
assert.equal(vsRes.data?.ok, false)
assert.equal(vsRes.data?.hotkeyAvailable, false)
assert.ok(String(vsRes.text).includes('急停热键不可用'))

// 5i) v0.16.15 V3j: monotonic emergency stop reconciliation & host-side latch while sidecar is down
assert.equal(typeof hostMod.reconcileEmergencyState, 'function')
// Sidecar reporting false MUST NEVER clear hostStopped=true, and MUST request sidecar push!
const recKeep = hostMod.reconcileEmergencyState(true, { emergencyStopped: false })
assert.equal(recKeep.emergencyStopped, true, 'sidecar false must NEVER clear host emergencyStopped')
assert.equal(recKeep.needsSidecarPush, true, 'hostStopped=true with sidecar false MUST trigger push')
const recKeepNested = hostMod.reconcileEmergencyState(true, { companion: { driver: { emergencyStopped: false } } })
assert.equal(recKeepNested.emergencyStopped, true)
assert.equal(recKeepNested.needsSidecarPush, true)
// Sidecar reporting true or EMERGENCY_STOPPED error raises false -> true
assert.deepEqual(hostMod.reconcileEmergencyState(false, { driver: { emergencyStopped: true } }), {
  emergencyStopped: true,
  needsSidecarPush: false,
})
assert.deepEqual(hostMod.reconcileEmergencyState(false, { error: 'EMERGENCY_STOPPED: locked' }), {
  emergencyStopped: true,
  needsSidecarPush: false,
})
// Both false stays false
assert.deepEqual(hostMod.reconcileEmergencyState(false, { emergencyStopped: false }), {
  emergencyStopped: false,
  needsSidecarPush: false,
})

// Trigger emergency_stop while sidecar is down (missing python) -> host MUST latch & refuse game_act + vision_action!
try {
  await gameActTool.execute({ action: 'emergency_stop', reason: 'V3J_UNIT_DOWN' })
} catch {}
const blockedTapDown = await gameActTool.execute({ action: 'tap', key: 'shift', dryRun: true })
assert.equal(blockedTapDown.data?.ok, false)
assert.equal(blockedTapDown.data?.error, 'EMERGENCY_STOPPED')
const vaTool = registeredTools.get('vision_action')
const blockedVaDown = await vaTool.execute({ action: 'key', key: 'shift' })
assert.equal(blockedVaDown.data?.ok, false)
assert.equal(blockedVaDown.data?.error, 'EMERGENCY_STOPPED')

// 5j) v0.16.16 tests:
//     (1) /act and non-estop /companion/game/act disable auto-retry; emergency_stop keeps retry
assert.equal(hostMod.shouldRetrySidecarCall('/act', { action: 'click', x: 10, y: 10 }), false)
assert.equal(hostMod.shouldRetrySidecarCall('/act', { batch: [{ action: 'key', key: 'shift' }] }), false)
assert.equal(hostMod.shouldRetrySidecarCall('/companion/game/act', { action: 'tap', key: 'w' }), false)
assert.equal(hostMod.shouldRetrySidecarCall('/companion/game/act', { action: 'hold', key: 'w' }), false)
assert.equal(hostMod.shouldRetrySidecarCall('/companion/game/act', { action: 'mouse_rel', dx: 5, dy: 0 }), false)
assert.equal(hostMod.shouldRetrySidecarCall('/companion/game/act', { action: 'mouse_click', button: 'left' }), false)
assert.equal(hostMod.shouldRetrySidecarCall('/companion/game/act', { action: 'sequence', steps: [] }), false)
assert.equal(hostMod.shouldRetrySidecarCall('/companion/game/act', { action: 'emergency_stop', reason: 'TEST' }), true)
assert.equal(hostMod.shouldRetrySidecarCall('/health', undefined), true)
assert.equal(hostMod.shouldRetrySidecarCall('/health', undefined, { retryOnNetErr: false }), false)

//     (2) companion_speak description no longer falsely claims danmaku push
const speakTool = registeredTools.get('companion_speak')
assert.ok(speakTool, 'companion_speak must be registered')
assert.ok(speakTool.description.includes('不推送屏幕弹幕层'), `Unexpected companion_speak desc: ${speakTool.description}`)

//     (3) Host-side emergency stop persistence survives full DSH restart while sidecar is down!
//         In 5i above, emergency_stop ran on mainTmpDataDir while sidecar was down -> file MUST exist on disk!
const estopPath1 = join(mainTmpDataDir, 'emergency_stop.json')
assert.equal(fs.existsSync(estopPath1), true, 'Host MUST persist emergency_stop.json even when sidecar is down')
assert.equal(hostMod.readPersistedEmergencyStop(estopPath1), true)

//         Simulate a brand-new DSH restart (new apply() instance pointing to SAME mainTmpDataDir, sidecar STILL down!)
{
  const rebootDisposers = []
  const rebootTools = new Map()
  const rebootLog = { info() {}, warn() {}, error() {}, debug() {} }
  const rebootCtx = {
    logger: Object.assign(() => rebootLog, rebootLog),
    effect(fn) { const d = fn(); if (typeof d === 'function') rebootDisposers.push(d); return d },
    on() { return () => {} },
    inject(deps, cb) { if (deps.includes('tools')) cb({ tools: { register(t) { rebootTools.set(t.name, t) } } }) },
    get() { return null },
  }
  hostMod.apply(rebootCtx, {
    python: '__omnivision_unit_test_missing_python__',
    dataDir: mainTmpDataDir,
    profile: 'standard',
    allowCloud: false,
  })
  const rGameAct = await rebootTools.get('companion_game_act').execute({ action: 'tap', key: 'shift', dryRun: true })
  assert.equal(rGameAct.data?.ok, false)
  assert.equal(rGameAct.data?.error, 'EMERGENCY_STOPPED')
  const rVisionAct = await rebootTools.get('vision_action').execute({ action: 'key', key: 'shift' })
  assert.equal(rVisionAct.data?.ok, false)
  assert.equal(rVisionAct.data?.error, 'EMERGENCY_STOPPED')
  for (const d of rebootDisposers.reverse()) { try { d() } catch {} }
}

//     (4) Non-estop mouse/keyboard failure on fresh (non-stopped) instance returns "是否已执行未知，先看屏幕"
{
  const freshDir = fs.mkdtempSync(join(os.tmpdir(), 'omnivision-retry-test-'))
  const fDisposers = []
  const fTools = new Map()
  const fLog = { info() {}, warn() {}, error() {}, debug() {} }
  const fCtx = {
    logger: Object.assign(() => fLog, fLog),
    effect(fn) { const d = fn(); if (typeof d === 'function') fDisposers.push(d); return d },
    on() { return () => {} },
    inject(deps, cb) { if (deps.includes('tools')) cb({ tools: { register(t) { fTools.set(t.name, t) } } }) },
    get() { return null },
  }
  try {
    hostMod.apply(fCtx, {
      python: '__omnivision_unit_test_missing_python__',
      dataDir: freshDir,
      profile: 'standard',
      allowCloud: false,
    })
    const actFail = await fTools.get('vision_action').execute({ action: 'key', key: 'shift' })
    assert.equal(actFail.data?.ok, false)
    assert.equal(actFail.data?.executionUnknown, true)
    assert.ok(String(actFail.text).includes('是否已执行未知，先看屏幕'), `Expected unknown-execution text, got: ${actFail.text}`)

    const gameFail = await fTools.get('companion_game_act').execute({ action: 'tap', key: 'shift', dryRun: true })
    assert.equal(gameFail.data?.ok, false)
    assert.equal(gameFail.data?.executionUnknown, true)
    assert.ok(String(gameFail.text).includes('是否已执行未知，先看屏幕'), `Expected unknown-execution text, got: ${gameFail.text}`)

    // Corrupt emergency_stop.json -> fail-closed true
    const corruptEstop = join(freshDir, 'emergency_stop.json')
    fs.writeFileSync(corruptEstop, '{bad-json', 'utf8')
    assert.equal(hostMod.readPersistedEmergencyStop(corruptEstop), true)
    hostMod.clearPersistedEmergencyStop(corruptEstop)
    assert.equal(hostMod.readPersistedEmergencyStop(corruptEstop), false)
  } finally {
    for (const d of fDisposers.reverse()) { try { d() } catch {} }
    fs.rmSync(freshDir, { recursive: true, force: true })
  }
}

// 5k) v0.17.9 tests:
//     (1) Gamepad tool parity: registered, no auto-retry except emergency_stop, refuses reset_stop, blocks on estop, returns executionUnknown on disconnect
assert.equal(hostMod.shouldRetrySidecarCall('/companion/gamepad/act', { action: 'button', button: 'a' }), false)
assert.equal(hostMod.shouldRetrySidecarCall('/companion/gamepad/act', { action: 'stick', stick: 'left', x: 0.5, y: 0 }), false)
assert.equal(hostMod.shouldRetrySidecarCall('/companion/gamepad/act', { action: 'trigger', trigger: 'rt', value: 1 }), false)
assert.equal(hostMod.shouldRetrySidecarCall('/companion/gamepad/act', { action: 'sequence', steps: [] }), false)
assert.equal(hostMod.shouldRetrySidecarCall('/companion/gamepad/act', { action: 'emergency_stop', reason: 'TEST' }), true)

const gpTool = registeredTools.get('companion_gamepad_act')
assert.ok(gpTool, 'companion_gamepad_act must be registered')
assert.equal(gpTool.description.includes('reset_stop'), false, 'reset_stop must not be offered in gamepad tool description')
const gpResetRefused = await gpTool.execute({ action: 'reset_stop' }, {})
assert.equal(gpResetRefused.data?.ok, false)
assert.equal(gpResetRefused.data?.error, 'RESET_STOP_USER_ONLY')

// On stopped host (from 5i), gamepad actions MUST be rejected with EMERGENCY_STOPPED
const gpBlocked = await gpTool.execute({ action: 'button', button: 'x', dryRun: true }, {})
assert.equal(gpBlocked.data?.ok, false)
assert.equal(gpBlocked.data?.error, 'EMERGENCY_STOPPED')

//     (2) vision_look schema includes `force` parameter & buildSidecarSpawnArgs passes --parent-pid + --watch-stdin
const lookTool = registeredTools.get('vision_look')
assert.ok(lookTool?.parameters?.properties?.force, 'vision_look MUST expose force parameter')
const spawnArgs17 = hostMod.buildSidecarSpawnArgs({ dataDir: '/tmp/d', runtime: { profile: 'standard', allowCloud: false } })
assert.ok(spawnArgs17.includes('--parent-pid'), 'spawn args MUST include --parent-pid')
assert.ok(spawnArgs17.includes('--watch-stdin'), 'spawn args MUST include --watch-stdin')

//     (3) Fresh (non-stopped) gamepad failure returns "是否已执行未知，先看屏幕"
{
  const freshGpDir = fs.mkdtempSync(join(os.tmpdir(), 'omnivision-gp-test-'))
  const gDisposers = []
  const gTools = new Map()
  const gLog = { info() {}, warn() {}, error() {}, debug() {} }
  const gCtx = {
    logger: Object.assign(() => gLog, gLog),
    effect(fn) { const d = fn(); if (typeof d === 'function') gDisposers.push(d); return d },
    on() { return () => {} },
    inject(deps, cb) { if (deps.includes('tools')) cb({ tools: { register(t) { gTools.set(t.name, t) } } }) },
    get() { return null },
  }
  try {
    hostMod.apply(gCtx, {
      python: '__omnivision_unit_test_missing_python__',
      dataDir: freshGpDir,
      profile: 'standard',
      allowCloud: false,
    })
    const gpFail = await gTools.get('companion_gamepad_act').execute({ action: 'button', button: 'a', dryRun: true }, {})
    assert.equal(gpFail.data?.ok, false)
    assert.equal(gpFail.data?.executionUnknown, true)
    assert.ok(String(gpFail.text).includes('是否已执行未知，先看屏幕'), `Expected unknown-execution text, got: ${gpFail.text}`)
  } finally {
    for (const d of gDisposers.reverse()) { try { d() } catch {} }
    fs.rmSync(freshGpDir, { recursive: true, force: true })
  }
}

// 5l) v0.17.10 tests:
//     (1) vision_understand schema exposes `force` parameter
const understandTool = registeredTools.get('vision_understand')
assert.ok(understandTool?.parameters?.properties?.force, 'vision_understand MUST expose force parameter')

//     (2) Sidecar.stop({ syncOnly: true }) MUST close stdin and NOT immediately process.kill an already-ready sidecar,
//         while still cleaning up unready startup handles!
assert.equal(typeof hostMod.Sidecar, 'function', 'Sidecar class should be exported for syncOnly unit test')
{
  const origKill = process.kill
  const killCalls = []
  process.kill = (pid, sig) => {
    killCalls.push({ pid, sig })
  }
  try {
    // Case A: ready sidecar -> syncOnly closes stdin, does NOT call process.kill!
    const sReady = new hostMod.Sidecar({ info() {}, warn() {} }, { dataDir: mainTmpDataDir })
    let stdinEnded = false
    let stdinDestroyed = false
    sReady.proc = {
      pid: 99101,
      exitCode: null,
      _ovReady: true,
      _ovChildPid: 99102,
      stdin: {
        end() { stdinEnded = true },
        destroy() { stdinDestroyed = true },
      },
      once() {},
    }
    sReady.port = 12345
    sReady.childPid = 99102
    sReady.stop({ permanent: true, syncOnly: true })
    assert.equal(stdinEnded, true, 'syncOnly MUST end stdin pipe')
    assert.equal(stdinDestroyed, true, 'syncOnly MUST destroy stdin pipe')
    assert.equal(killCalls.length, 0, `syncOnly on ready sidecar MUST NOT immediately process.kill, got: ${JSON.stringify(killCalls)}`)

    // Case B: unready startup handle -> syncOnly cleans up pending launcher/child PIDs
    const sUnready = new hostMod.Sidecar({ info() {}, warn() {} }, { dataDir: mainTmpDataDir })
    sUnready.proc = {
      pid: 99201,
      exitCode: null,
      _ovReady: false,
      _ovChildPid: 0,
      stdin: { end() {}, destroy() {} },
      once() {},
    }
    sUnready.stop({ permanent: true, syncOnly: true })
    assert.ok(killCalls.some((k) => k.pid === 99201), 'syncOnly on unready sidecar MUST clean up pending handle')
  } finally {
    process.kill = origKill
  }
}

// Clean up main fakeCtx disposers & temp dataDir so no timers/processes/files linger
for (const d of mainDisposers.reverse()) {
  try { d() } catch {}
}
fs.rmSync(mainTmpDataDir, { recursive: true, force: true })

// 6. Event coalescing
const merged = hostMod.coalesceCompanionEvents([
  { seq: 1, kind: 'watch_frame', frame: 'a.jpg', transcript: '第一句' },
  { seq: 2, kind: 'watch_frame', frame: 'b.jpg', transcript: '第二句' },
  { seq: 3, kind: 'ptt_voice', transcript: '别剧透' },
  { seq: 4, kind: 'watch_frame', frame: 'c.jpg', transcript: '第三句' },
])
assert.equal(merged.length, 3)
assert.equal(merged[0].frame, 'b.jpg')
assert.equal(merged[0].coalescedCount, 2)
assert.equal(merged[1].kind, 'ptt_voice')

// 7. Offline DSH session repair tool (tools/repair_dsh_session.mjs) safety & regression tests
const repairMod = await import(pathToFileURL(join(repo, 'tools', 'repair_dsh_session.mjs')).href)

assert.throws(() => repairMod.parseCliArgs(['node', 'repair.mjs', '--rollback-seq', '10', '--dryrun', 'a.zstd']), /未知参数/)
assert.throws(() => repairMod.parseCliArgs(['node', 'repair.mjs', '--repair-frames', '--write', '--dry-run', 'a.zstd']), /冲突/)
assert.equal(repairMod.parseCliArgs(['node', 'repair.mjs', '--repair-frames', 'a.zstd']).write, false)
assert.equal(repairMod.parseCliArgs(['node', 'repair.mjs', '--repair-frames', '--write', 'a.zstd']).write, true)

// 7a) Structural stripping preserves code blocks & valid attachment images
const samplePoisonedRec = {
  seq: 42,
  type: 'agent/inbox/spliced',
  payload: {
    message: {
      role: 'user',
      content: [
        { type: 'image_url', image_url: { url: 'data:image/jpeg;base64,AAA' } },
        { type: 'image', data: 'BARE_NO_ATTACHMENT' },
        { type: 'image', attachment: { attachmentId: 'att_keep_me' } },
        { type: 'text', text: '示例代码: {"type":"image_url","url":"data:image/png;base64,DOC"}' },
      ],
    },
  },
}
const stripped = repairMod.stripPoisonedImageBlocksFromRecord(samplePoisonedRec)
assert.equal(stripped.replaced, 2)
assert.equal(stripped.record.payload.message.content[2].type, 'image')
assert.ok(stripped.record.payload.message.content[3].text.includes('data:image/png;base64,DOC'))

// 7b) Repeat-loop detection (--find-repeats) + rollback snapping + non-assistant role guard + no-turn-end safety
const repeatSessionRecords = [
  { type: 'session/header', seq: 0, version: 4 },
  { type: 'user/message', seq: 1, payload: { message: { role: 'user', content: [{ type: 'text', text: '讲个故事' }] } } },
  { type: 'assistant/message', seq: 2, payload: { message: { role: 'assistant', content: [{ type: 'text', text: '从前有座深海灯塔，住着一只喜欢看星星的小鲸鱼，每天晚上都会记录潮汐变化。' }] } } },
  { type: 'turn/end', seq: 3 },
  { type: 'user/message', seq: 4, payload: { message: { role: 'user', content: [{ type: 'text', text: '继续' }] } } },
  { type: 'assistant/message', seq: 5, payload: { message: { role: 'assistant', content: [{ type: 'text', text: '好的好的没问题，我们马上开始检查一下今天的状态，一切都很正常呢！' }] } } },
  { type: 'turn/end', seq: 6 },
  { type: 'user/message', seq: 7, payload: { message: { role: 'user', content: [{ type: 'text', text: '换个话题' }] } } },
  { type: 'assistant/message', seq: 8, payload: { message: { role: 'assistant', content: [{ type: 'text', text: '好的好的没问题，我们马上开始检查一下今天的状态，一切都很正常呢！' }] } } },
  { type: 'turn/end', seq: 9 },
  { type: 'turn/start', seq: 10 },
  { type: 'assistant/message', seq: 11, payload: { message: { role: 'assistant', content: [{ type: 'text', text: '好的好的没问题，我们马上开始检查一下今天的状态，一切都很正常呢！' }] } } },
]
const repReport = repairMod.findRepeatingTurns(repeatSessionRecords, { threshold: 0.6, window: 3 })
assert.equal(repReport.assistantCount, 4)
assert.equal(repReport.repeatCount, 2)
assert.equal(repReport.firstRepeatSeq, 8)
assert.equal(repReport.recommendedRollbackSeq, 6)

const repLines = repeatSessionRecords.map((r) => JSON.stringify(r))
const rbSnapped = repairMod.rollbackRecordsToSeq(repLines, repeatSessionRecords, 10)
assert.equal(rbSnapped.appliedSeq, 9)
assert.equal(rbSnapped.lastKeptType, 'turn/end')
assert.equal(rbSnapped.snappedToCleanBoundary, true)

const toolWithAssistantType = {
  type: 'turn/assistant_tool_result',
  seq: 20,
  payload: { message: { role: 'tool', content: [{ type: 'text', text: '不应该被当成助手复读' }] } },
}
assert.equal(repairMod.extractAssistantTextFromRecord(toolWithAssistantType), '')

const noTurnEndRecs = [
  { type: 'session/header', seq: 0 },
  { type: 'user/message', seq: 1 },
  { type: 'assistant/message', seq: 2 },
]
const rbNoEnd = repairMod.rollbackRecordsToSeq(noTurnEndRecs.map((x) => JSON.stringify(x)), noTurnEndRecs, 2)
assert.equal(rbNoEnd.appliedSeq, 2)
assert.equal(rbNoEnd.keptCount, 3)

// 7c) Windows drive-letter case-insensitive isMain guard check
const repairSrc = fs.readFileSync(join(repo, 'tools', 'repair_dsh_session.mjs'), 'utf8')
assert.ok(repairSrc.includes("process.platform === 'win32' ? a.toLowerCase() === b.toLowerCase()"), 'Windows case-insensitive isMain guard missing')

// 7d) End-to-end zstd CLI & torn-tail recovery tests
if (typeof zlib.zstdCompressSync === 'function' && typeof zlib.zstdDecompressSync === 'function') {
  const tmpDir = fs.mkdtempSync(join(os.tmpdir(), 'omnivision-repair-test-'))
  try {
    const sesFile = join(tmpDir, 'session.v4.jsonl.zstd')
    const packed = repairMod.repackSessionLines(repLines, { chunkSize: 3 })
    fs.writeFileSync(sesFile, packed.buffer)
    const origBytes = fs.readFileSync(sesFile)

    // Torn tail scanning test
    const tornBuf = Buffer.concat([packed.buffer, packed.buffer.subarray(0, 7)])
    const tornScan = repairMod.scanZstdFrames(tornBuf, { allowTornTail: true })
    assert.equal(tornScan.ranges.length, packed.frameCount)
    assert.equal(tornScan.tornTailBytes, 7)

    // --strip-images --write with 0 poisoned blocks MUST NOT rewrite file or create backup!
    assert.equal(repairMod.runCli(['node', 'repair.mjs', '--strip-images', '--write', sesFile]), 0)
    assert.deepEqual(fs.readFileSync(sesFile), origBytes)
    assert.equal(fs.readdirSync(tmpDir).length, 1, '0-change --strip-images must not create backup or rewrite')

    // --rollback-seq 0 --write blocked (exit 3)
    assert.equal(repairMod.runCli(['node', 'repair.mjs', '--rollback-seq', '0', '--write', sesFile]), 3)
    assert.deepEqual(fs.readFileSync(sesFile), origBytes)

    // --out same file with --write MUST create backup first
    assert.equal(repairMod.runCli(['node', 'repair.mjs', '--rollback-seq', '6', '--write', '--out', sesFile, sesFile]), 0)
    assert.ok(fs.existsSync(sesFile + '.before-rollback'))
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true })
  }
}

// 8. Client JS syntax & no unauthenticated localhost fetch
const clientSrc = fs.readFileSync(join(repo, 'plugin', 'client.js'), 'utf8')
new Function('window', clientSrc)
assert.equal(clientSrc.includes('http://127.0.0.1:'), false, 'client.js must not make unauthenticated localhost requests')

console.log('ALL v0.17.10 JS SYNTAX, WATERFALL PRE-STEP, T1/T2/T3, V3e & CLI SAFETY ASSERTIONS PASSED')
