import { afterEach, beforeAll, beforeEach, describe, expect, it, vi, type Mock } from "vitest"
import { act, render, screen, waitFor, fireEvent } from "@testing-library/react"
import "@testing-library/jest-dom"

import SignupClient from "@/app/(auth)/signup/signup-client"
import { featureFlagsManager } from "@/config/features"

// Company, Employee Range, Country and Phone are lead fields for the hosted
// product. On a self-hosted install (one workspace per install,
// RSYNC_SINGLE_WORKSPACE=true, surfaced as /api/v1/features single_workspace)
// the person signing up is the operator of their own copy: asking for their
// company size and phone number there is a sales form with nobody behind it.
//
// The fields show only once the flags have resolved to "not single-workspace";
// while they load they stay hidden, so a self-host never flashes them.

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(""),
}))
vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={typeof href === "string" ? href : "#"} {...rest}>
      {children}
    </a>
  ),
}))
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

beforeAll(() => {
  window.ResizeObserver ||= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  if (!Element.prototype.hasPointerCapture) Element.prototype.hasPointerCapture = () => false
  if (!Element.prototype.scrollIntoView) Element.prototype.scrollIntoView = () => {}
})

let fetchMock: Mock

beforeEach(() => {
  vi.clearAllMocks()
  featureFlagsManager.resetFlags()
  fetchMock = vi.fn(async () => ({ ok: false, status: 409, json: async () => ({ error: "Email already registered" }) }))
  vi.stubGlobal("fetch", fetchMock)
})

afterEach(() => {
  vi.unstubAllGlobals()
  featureFlagsManager.resetFlags()
})

function resolveFlags(singleWorkspace: boolean) {
  act(() => {
    featureFlagsManager.updateFlags({ singleWorkspace })
    featureFlagsManager.markResolved()
  })
}

const LEAD_LABELS = [/^company$/i, /employee range/i, /^country$/i, /^phone$/i]

function submittedBody(): Record<string, unknown> {
  const call = fetchMock.mock.calls.find(([url]) => String(url).includes("/api/v1/auth/register"))
  expect(call, "the form never posted to /auth/register").toBeTruthy()
  return JSON.parse((call![1] as RequestInit).body as string)
}

function fillAndSubmit() {
  fireEvent.change(screen.getByLabelText(/work email/i), { target: { value: "bob@acme.com" } })
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "password123" } })
  fireEvent.change(screen.getByLabelText(/confirm password/i), { target: { value: "password123" } })
  fireEvent.click(screen.getByRole("button", { name: /create account/i }))
}

describe("Sign-up lead fields follow the single-workspace flag", () => {
  it("hides company, employee range, country and phone on a single-workspace install", async () => {
    render(<SignupClient />)
    resolveFlags(true)

    for (const label of LEAD_LABELS) expect(screen.queryByLabelText(label)).toBeNull()

    fillAndSubmit()
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    const body = submittedBody()
    expect(body.email).toBe("bob@acme.com")
    for (const key of ["company", "phone", "country", "employee_range"]) expect(body).not.toHaveProperty(key)
  })

  it("keeps them hidden while the flags are still loading", () => {
    render(<SignupClient />)

    for (const label of LEAD_LABELS) expect(screen.queryByLabelText(label)).toBeNull()
    // The rest of the form is there: hiding is not a blank page.
    expect(screen.getByLabelText(/work email/i)).toBeInTheDocument()
  })

  // Control: without it, a form that never rendered these fields would pass both
  // tests above.
  it("shows them, and sends them, on a multi-workspace (hosted) install", async () => {
    render(<SignupClient />)
    resolveFlags(false)

    for (const label of LEAD_LABELS) expect(await screen.findByLabelText(label)).toBeInTheDocument()

    fireEvent.change(screen.getByLabelText(/^company$/i), { target: { value: "Acme" } })
    fillAndSubmit()
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    expect(submittedBody()).toMatchObject({ company: "Acme", phone: "", country: "", employee_range: "" })
  })
})
