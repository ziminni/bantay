import assert from 'node:assert/strict'
import { beforeEach, describe, it } from 'node:test'

// Minimal in-memory localStorage for Node test environment
const memoryStore = new Map<string, string>()
Object.defineProperty(globalThis, 'localStorage', {
  value: {
    getItem: (k: string) => memoryStore.get(k) ?? null,
    setItem: (k: string, v: string) => memoryStore.set(k, String(v)),
    removeItem: (k: string) => memoryStore.delete(k),
    clear: () => memoryStore.clear(),
  },
  configurable: true,
})

import { login, logout, session, updateProfile, wasLoggedOutOnPurpose } from '../src/api/auth.ts'
import { cleanParams } from '../src/api/client.ts'
import { ApiError, errorMessage } from '../src/api/errors.ts'
import { LOG_FILTER_DEFAULTS, toEntryParams } from '../src/features/entry-logs/filters.ts'
import { BIOMETRIC_STEPS, TOTAL_BIOMETRIC_TARGET } from '../src/lib/biometrics.ts'
import { cn } from '../src/lib/cn.ts'
import {
  CAMERA_ROLE_LABELS,
  DEFAULT_COOLDOWN_SECONDS,
  DEFAULT_MATCH_THRESHOLD,
  MAX_ENROLLMENT_PHOTOS,
  MIN_ENROLLMENT_PHOTOS,
  toOptions,
} from '../src/lib/constants.ts'
import {
  formatBytes,
  formatDate,
  formatDuration,
  formatHour,
  formatOpeningHours,
  formatSimilarity,
  formatTimeOfDay,
  isoToLocalInput,
  localInputToIso,
  manilaHour,
  pluralize,
} from '../src/lib/format.ts'
import { initials } from '../src/lib/initials.ts'
import { safeNext } from '../src/lib/safeNext.ts'

describe('Security & Navigation Helpers (UC-01)', () => {
  it('safeNext allows internal paths and blocks external/protocol-relative redirects', () => {
    assert.equal(safeNext('/logs'), '/logs')
    assert.equal(safeNext('/enroll?person=5'), '/enroll?person=5')
    assert.equal(safeNext('https://evil.example/phish'), '/dashboard')
    assert.equal(safeNext('//evil.example/phish'), '/dashboard')
    assert.equal(safeNext(null), '/dashboard')
    assert.equal(safeNext(''), '/dashboard')
  })

  it('initials skips academic honorifics and handles single/empty names', () => {
    assert.equal(initials('Shauntie Velasco'), 'SV')
    assert.equal(initials('Dr. Ramon Salazar'), 'RS')
    assert.equal(initials('Engr. Jan Eduard Sanchez'), 'JS')
    assert.equal(initials('Admin'), 'AD')
    assert.equal(initials('   '), '?')
  })

  it('cn joins truthy class names only', () => {
    const isHidden = Boolean(0)
    assert.equal(cn('px-4', isHidden && 'hidden', null, undefined, 'py-2'), 'px-4 py-2')
  })
})

describe('Session & Profile State (UC-01)', () => {
  beforeEach(() => {
    memoryStore.clear()
    logout()
  })

  it('rejects empty credentials with HTTP 422 ApiError', async () => {
    await assert.rejects(() => login('   ', 'secret'), (err: unknown) => {
      if (!(err instanceof ApiError)) return false
      assert.equal(err.status, 422)
      return true
    })
  })

  it('persists signed-in session, updates displayName, and clears on logout', async () => {
    const s = await login('  admin_user  ', 'pw123')
    assert.equal(s.username, 'admin_user')
    assert.equal(session.get()?.displayName, 'admin_user')

    const updated = await updateProfile({ displayName: 'Lab Admin CISC' })
    assert.equal(updated.displayName, 'Lab Admin CISC')

    await assert.rejects(() => updateProfile({ displayName: 'x'.repeat(85) }), ApiError)

    logout()
    assert.equal(session.get(), null)
    assert.equal(wasLoggedOutOnPurpose(), true)
  })
})

describe('Biometric Pose Configuration & Enrollment Constants (UC-02)', () => {
  it('defines 5 guided head-pose stages summing to 10 target frames within limits', () => {
    assert.equal(BIOMETRIC_STEPS.length, 5)
    assert.equal(TOTAL_BIOMETRIC_TARGET, 10)
    assert.ok(TOTAL_BIOMETRIC_TARGET >= MIN_ENROLLMENT_PHOTOS)
    assert.ok(TOTAL_BIOMETRIC_TARGET <= MAX_ENROLLMENT_PHOTOS)
    assert.equal(DEFAULT_MATCH_THRESHOLD, 0.45)
    assert.equal(DEFAULT_COOLDOWN_SECONDS, 120)
    assert.equal(toOptions(CAMERA_ROLE_LABELS).length, 2)
  })
})

describe('Manila Time-Zone & Display Formatting (UC-03, UC-06)', () => {
  it('converts UTC timestamps to Asia/Manila (UTC+8) hours and inputs', () => {
    // 16:30 UTC on Nov 29 is 00:30 Manila on Nov 30
    const utcIso = '2026-11-29T16:30:00.000Z'
    assert.equal(manilaHour(utcIso), 0)
    assert.equal(isoToLocalInput(utcIso), '2026-11-30T00:30')
    assert.equal(localInputToIso('2026-11-30T00:30'), utcIso)
    assert.equal(formatDate(null), '—')
  })

  it('formats similarity percentages, durations, hours, schedules, and byte sizes', () => {
    assert.equal(formatSimilarity(0.814), '81%')
    assert.equal(formatSimilarity(null), '—')
    assert.equal(formatDuration(0), 'Off')
    assert.equal(formatDuration(45), '45 s')
    assert.equal(formatDuration(120), '2 min')
    assert.equal(formatDuration(3600), '1 h')
    assert.equal(formatHour(0), '12 AM')
    assert.equal(formatHour(13), '1 PM')
    assert.equal(formatTimeOfDay('07:30:00'), '7:30 AM')
    assert.equal(formatOpeningHours('07:00:00', '18:00:00'), '7:00 AM – 6:00 PM')
    assert.equal(formatOpeningHours(null, null), 'Not set')
    assert.equal(formatBytes(512), '512 B')
    assert.equal(formatBytes(2048), '2 KB')
    assert.equal(formatBytes(5 * 1024 * 1024), '5.0 MB')
    assert.equal(pluralize(1, 'entry', 'entries'), '1 entry')
    assert.equal(pluralize(4, 'entry', 'entries'), '4 entries')
  })
})

describe('Entry Log Query Filters & API Error Mapping (UC-06)', () => {
  it('maps URL log filters to typed API query params and strips blanks', () => {
    const empty = toEntryParams(LOG_FILTER_DEFAULTS)
    assert.deepEqual(cleanParams(empty), {})

    const custom = toEntryParams({
      ...LOG_FILTER_DEFAULTS,
      q: 'Juan',
      lab_id: '2',
      status: 'MATCHED',
      range: 'custom',
      from: '2026-11-01T08:00',
      to: '2026-11-01T17:00',
    })
    assert.equal(custom.q, 'Juan')
    assert.equal(custom.lab_id, 2)
    assert.equal(custom.status, 'MATCHED')
    assert.equal(custom.date_from, '2026-11-01T00:00:00.000Z')
    assert.equal(custom.date_to, '2026-11-01T09:00:00.000Z')
  })

  it('maps today and 7d relative filter presets to ISO timestamps', () => {
    const todayParams = toEntryParams({ ...LOG_FILTER_DEFAULTS, range: 'today' })
    const weekParams = toEntryParams({ ...LOG_FILTER_DEFAULTS, range: '7d' })
    assert.ok(todayParams.date_from)
    assert.ok(weekParams.date_from)
    assert.ok(new Date(weekParams.date_from!).getTime() < new Date(todayParams.date_from!).getTime())
  })

  it('extracts readable API error details across error types', () => {
    assert.equal(errorMessage(new ApiError(409, 'Duplicate ID number.')), 'Duplicate ID number.')
    assert.equal(errorMessage(new Error('Boom')), 'Boom')
    assert.equal(errorMessage('unknown'), 'Something went wrong.')
  })
})
