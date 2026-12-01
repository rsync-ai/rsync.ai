import { beforeEach, describe, expect, it, vi } from "vitest"
import { act, render, screen } from "@testing-library/react"
import "@testing-library/jest-dom"
import { useEffect } from "react"

import { DashboardShell } from "@/components/layout/DashboardShell"
import { ACTIVE_WORKSPACE_KEY, setActiveWorkspaceId } from "@/lib/workspace/active-workspace"

// The bug class: a page that loads its data once, on mount, keeps showing the
// previous workspace's rows after a switch until the user reloads. Pages used to
// opt in one by one (subscribe to the change event, refetch), and about half
// never did. The shell now re-mounts the page whenever the active workspace
// changes, so every page under it — including ones written later — refetches.

const nav = { pathname: "/models" }
vi.mock("next/navigation", () => ({ usePathname: () => nav.pathname }))
vi.mock("@/lib/assistant/use-dock-width", () => ({ useDockWidthVar: () => {} }))

let mounts = 0
// Exactly the shape of the pages that never subscribed: fetch in a mount effect.
function MountOnlyPage() {
  useEffect(() => {
    mounts += 1
  }, [])
  return <p>page</p>
}

function renderShell() {
  return render(
    <DashboardShell banners={<div>banner</div>}>
      <MountOnlyPage />
    </DashboardShell>,
  )
}

beforeEach(() => {
  mounts = 0
  nav.pathname = "/models"
  window.localStorage.setItem(ACTIVE_WORKSPACE_KEY, "ws-a")
})

describe("DashboardShell — the page follows the active workspace", () => {
  it("re-mounts the page when the workspace is switched in this tab", async () => {
    renderShell()
    expect(mounts).toBe(1)

    await act(async () => {
      setActiveWorkspaceId("ws-b")
    })

    expect(mounts).toBe(2)
    expect(screen.getByText("page")).toBeInTheDocument()
  })

  it("re-mounts the page when another tab switches workspace", async () => {
    renderShell()

    // What a background tab receives: the value already written, then a storage event.
    await act(async () => {
      window.localStorage.setItem(ACTIVE_WORKSPACE_KEY, "ws-b")
      window.dispatchEvent(new StorageEvent("storage", { key: ACTIVE_WORKSPACE_KEY, newValue: "ws-b" }))
    })

    expect(mounts).toBe(2)
  })

  // Control: the event also fires when nothing changed (re-picking the current
  // workspace). A re-mount then would throw away the page's state for nothing.
  it("leaves the page alone when the same workspace is picked again", async () => {
    renderShell()

    await act(async () => {
      setActiveWorkspaceId("ws-a")
    })

    expect(mounts).toBe(1)
  })

  // A detail route is left for its list root by the header (scoped-routes.ts).
  // Re-mounting it first would fetch the old id under the new workspace and
  // flash its 404 on the way out.
  it("does not re-mount a detail route that the switch navigates away from", async () => {
    nav.pathname = "/models/2cb685ed-4cf7-445b-9f77-071794d25423"
    renderShell()

    await act(async () => {
      setActiveWorkspaceId("ws-b")
    })

    expect(mounts).toBe(1)
  })
})
