/**
 * The checklist's last step, "Run it, then ask a question of your data", read
 * /usage queries_used: the NL→SQL billing meter. That meter counts no SQL run in
 * the Explorer and no document find, and reads 0 again each new month, so a
 * workspace that queried its data in the Explorer kept "3 of 4 done" forever, and
 * one that had asked in an earlier month saw the checklist come back.
 *
 * The class: a one-time activation milestone read from a monthly billing meter.
 * /usage now reports has_queried (workspaces.first_query_at, stamped on every
 * answered question and never reset); the checklist and Home's server read go
 * through hasAskedAQuestion, and neither reads a meter directly (census below).
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi, type Mock } from "vitest"
import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { act, render, screen, waitFor } from "@testing-library/react"
import "@testing-library/jest-dom"

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  usePathname: () => "/",
}))
vi.mock("@/lib/api/auth-fetch", () => ({ authFetch: vi.fn() }))

import { authFetch } from "@/lib/api/auth-fetch"
import { FirstRunOnboarding } from "@/components/onboarding/FirstRunOnboarding"
import { hasAskedAQuestion } from "@/lib/onboarding/has-queried"

const mockFetch = authFetch as unknown as Mock

function res(status: number, body: unknown) {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: String(status),
    json: async () => body,
    text: async () => JSON.stringify(body),
  } as unknown as Response
}

// Steps 1–3 done (a source, a destination, a pipeline); step 4 is what each test sets.
const threeDone = { sourceCount: 1, destinationCount: 1, pipelineCount: 1, hasQueried: false }

function serveWorkspace(usage: Record<string, unknown>) {
  mockFetch.mockImplementation(async (path: string) => {
    if (path.startsWith("/api/v1/demo/status")) return res(200, { available: false })
    if (path.startsWith("/api/v1/usage")) return res(200, usage)
    return res(200, { total: 1, connections: [{}], pipelines: [{}] })
  })
}

const checklist = () => screen.queryByText(/Get your first sync running/)

beforeAll(() => {
  window.ResizeObserver ||= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
})

beforeEach(() => {
  mockFetch.mockReset()
  vi.spyOn(console, "warn").mockImplementation(() => {})
  vi.spyOn(console, "error").mockImplementation(() => {})
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe("FirstRunOnboarding — the last step", () => {
  it("retires once the workspace has run SQL in the Explorer (meter still 0)", async () => {
    serveWorkspace({ queries_used: 0, has_queried: true })
    render(<FirstRunOnboarding initial={threeDone} />)

    await waitFor(() => expect(mockFetch).toHaveBeenCalledWith("/api/v1/usage"))
    await waitFor(() => expect(checklist()).not.toBeInTheDocument())
  })

  it("stays retired in a new month: the meter resets, has_queried does not", async () => {
    // SSR already read it done; the browser re-read must agree.
    serveWorkspace({ queries_used: 0, has_queried: true })
    render(<FirstRunOnboarding initial={{ ...threeDone, hasQueried: true }} />)

    await waitFor(() => expect(mockFetch).toHaveBeenCalledWith("/api/v1/usage"))
    await act(async () => {
      await Promise.resolve()
    })
    expect(checklist()).not.toBeInTheDocument()
  })

  // The control: a workspace that has not asked anything still sees step 4 open.
  it("keeps the step open until a question is answered", async () => {
    serveWorkspace({ queries_used: 0, has_queried: false })
    render(<FirstRunOnboarding initial={threeDone} />)

    await waitFor(() => expect(checklist()).toBeInTheDocument())
    expect(screen.getByText(/3 of 4 done/)).toBeInTheDocument()
  })
})

describe("hasAskedAQuestion", () => {
  it.each([
    ["stamped, meter 0 (Explorer SQL, or a new month)", { has_queried: true, queries_used: 0 }, true],
    ["never asked", { has_queried: false, queries_used: 0 }, false],
    // A gateway older than has_queried: the meter is all there is.
    ["older gateway, NL this month", { queries_used: 2 }, true],
    ["older gateway, nothing", { queries_used: 0 }, false],
    ["unreadable", undefined, false],
  ])("%s", (_name, usage, want) => {
    expect(hasAskedAQuestion(usage as Parameters<typeof hasAskedAQuestion>[0])).toBe(want)
  })
})

// The class: no checklist step reads a /usage meter (they count this month, or
// one kind of query) directly. The last step goes through hasAskedAQuestion.
describe("no onboarding read takes a milestone from a usage meter", () => {
  const files = [
    "components/onboarding/FirstRunOnboarding.tsx",
    "app/(dashboard)/page.tsx",
  ]
  it.each(files)("%s", (file) => {
    const src = readFileSync(resolve(__dirname, "..", file), "utf8")
    const code = src
      .split("\n")
      .filter((line) => !/^\s*(\/\/|\*|\/\*)/.test(line))
      .join("\n")
    expect(code).not.toMatch(/queries_used|pipelines_used|\btransfer\b/)
    expect(code).toMatch(/hasAskedAQuestion\(/)
  })
})
