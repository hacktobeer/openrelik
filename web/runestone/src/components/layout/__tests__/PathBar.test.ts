/*
Copyright 2026 Google LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

// @vitest-environment happy-dom
import { defineComponent, nextTick } from 'vue'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { api } from '@/api'
import PathBar from '@/components/layout/PathBar.vue'
import { ensureRole, forgetRoles } from '@/composables/useFolderPermissions'
import { clearPromptState } from '@/composables/usePrompt'
import { clearQueryCache } from '@/composables/useQueryCache'
import { directives } from '@/directives'
import { useItemsStore } from '@/stores/items'
import { useModalStore } from '@/stores/modals'
import { useRootPagesStore } from '@/stores/rootPages'
import type { Item } from '@/types/item'

function makeRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', name: 'home', component: { template: '<div />' } },
      { path: '/folder/:id', name: 'folder', component: { template: '<div />' } },
      { path: '/folder/:folderId/file/:fileId', name: 'file', component: { template: '<div />' } },
    ],
  })
}

function makeItem(overrides: Partial<Item> & Pick<Item, 'id' | 'kind' | 'name'>): Item {
  return {
    parent: null,
    owner: 'analyst',
    modified: '2026-11-10T00:00:00Z',
    ...overrides,
  }
}

describe('PathBar', () => {
  let pinia: ReturnType<typeof createPinia>
  const writeText = vi.fn<(text: string) => Promise<void>>()
  const wrappers: { unmount: () => void }[] = []

  beforeEach(() => {
    Object.defineProperty(AbortController.prototype, Symbol.toStringTag, {
      value: 'AbortController',
      configurable: true,
    })
    clearQueryCache()
    clearPromptState()
    forgetRoles()
    pinia = createPinia()
    setActivePinia(pinia)

    writeText.mockReset()
    writeText.mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    })

    vi.spyOn(api.folders, 'getAllFolders').mockResolvedValue({
      folders: [],
      total_count: 0,
      page: 1,
      page_size: 40,
    })
  })

  afterEach(() => {
    while (wrappers.length > 0) {
      wrappers.pop()?.unmount()
    }
    clearQueryCache()
    clearPromptState()
    forgetRoles()
    vi.restoreAllMocks()
  })

  it('renders pending ellipsis when loading path, and renders breadcrumbs with copyable case badge', async () => {
    const router = makeRouter()
    await router.push('/folder/2')
    await router.isReady()

    const pendingWrapper = mount(PathBar, {
      props: { path: [], pending: true },
      global: { plugins: [pinia, router, directives] },
    })
    wrappers.push(pendingWrapper)
    expect(pendingWrapper.get('[aria-label="Loading folder path"]').text()).toBe('…')
    pendingWrapper.unmount()

    const caseRoot = makeItem({ id: 1, kind: 'folder', name: 'Case One', caseRef: 'CASE-101' })
    const evidence = makeItem({ id: 2, kind: 'folder', name: 'evidence', parent: 1 })
    const wrapper = mount(PathBar, {
      attachTo: document.body,
      props: { path: [caseRoot, evidence] },
      global: { plugins: [pinia, router, directives] },
    })
    wrappers.push(wrapper)

    expect(wrapper.text()).toContain('Case One')
    expect(wrapper.text()).toContain('evidence')
    const badge = wrapper.get('.badge')
    expect(badge.text()).toBe('CASE-101')

    await badge.trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith('CASE-101')
  })

  it('opens separator menus, navigates entries with keyboard, and closes on Escape, click-outside, or route change', async () => {
    const router = makeRouter()
    await router.push('/folder/2')
    await router.isReady()

    const itemsStore = useItemsStore()
    const rootPagesStore = useRootPagesStore()
    const caseRoot = makeItem({ id: 1, kind: 'folder', name: 'Case One' })
    const evidence = makeItem({ id: 2, kind: 'folder', name: 'evidence', parent: 1 })
    const timeline = makeItem({
      id: 3,
      kind: 'folder',
      name: 'timeline',
      parent: 1,
      workflowId: 12,
    })
    itemsStore.upsertItems([caseRoot, evidence, timeline])
    rootPagesStore.setRootPage('folders:root:s40:p1', {
      ids: [1],
      total: 1,
      page: 1,
      size: 40,
    })

    const wrapper = mount(PathBar, {
      attachTo: document.body,
      props: { path: [caseRoot, evidence] },
      global: { plugins: [pinia, router, directives] },
    })
    wrappers.push(wrapper)

    const sep0 = wrapper.get('[data-separator="0"]')
    await sep0.trigger('click')
    await nextTick()

    const menu = wrapper.get('[role="menu"]')
    expect(menu.text()).toContain('folders in Case One/')
    expect(menu.text()).toContain('evidence/')
    expect(menu.text()).toContain('timeline/')
    expect(menu.text()).toContain('workflow')

    const menuItems = wrapper.findAll('[data-menu-item]')
    expect(menuItems).toHaveLength(2)
    expect(document.activeElement).toBe(menuItems[0]!.element)

    // Keyboard navigation inside separator menu.
    await menu.trigger('keydown', { key: 'ArrowDown' })
    expect(document.activeElement).toBe(menuItems[1]!.element)

    await menu.trigger('keydown', { key: 'k' })
    expect(document.activeElement).toBe(menuItems[0]!.element)

    await menu.trigger('keydown', { key: 'Enter' })
    await menu.trigger('keydown', { key: 'x' })
    expect(wrapper.find('[role="menu"]').exists()).toBe(true)

    await menu.trigger('keydown', { key: 'Escape' })
    expect(wrapper.find('[role="menu"]').exists()).toBe(false)
    expect(document.activeElement).toBe(sep0.element)

    // Leaf folder has no trailing separator.
    expect(wrapper.find('[data-separator="1"]').exists()).toBe(false)

    // Outside pointerdown closes open separator menu.
    await sep0.trigger('click')
    await nextTick()
    expect(wrapper.find('[role="menu"]').exists()).toBe(true)
    document.body.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }))
    await nextTick()
    expect(wrapper.find('[role="menu"]').exists()).toBe(false)

    // Route change also closes open separator menu; clicking current folder entry closes it too.
    await sep0.trigger('click')
    await nextTick()
    expect(wrapper.find('[role="menu"]').exists()).toBe(true)
    await router.push('/folder/1')
    await flushPromises()
    expect(wrapper.find('[role="menu"]').exists()).toBe(false)

    await sep0.trigger('click')
    await nextTick()
    await wrapper.get('[data-menu-item]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="menu"]').exists()).toBe(false)

    // Separator after a folder with no subfolders lists "(no subfolders)".
    const leafFile = makeItem({ id: 99, kind: 'file', name: 'notes.txt', parent: 2, size: 12 })
    await wrapper.setProps({ path: [evidence, leafFile] })
    await wrapper.get('[data-separator="0"]').trigger('click')
    await nextTick()
    expect(wrapper.get('[role="menu"]').text()).toContain('(no subfolders)')
  })

  it('renames current folder inline when permitted and cancels on Escape or denied permission', async () => {
    const router = makeRouter()
    await router.push('/folder/2')
    await router.isReady()

    const folder = makeItem({ id: 2, kind: 'folder', name: 'evidence' })
    const mayRename = vi.fn<(item: Item) => Promise<boolean>>()

    const wrapper = mount(PathBar, {
      attachTo: document.body,
      props: { path: [folder], mayRename },
      global: { plugins: [pinia, router, directives] },
    })
    wrappers.push(wrapper)

    // Denied by mayRename -> stays button, no input.
    mayRename.mockResolvedValueOnce(false)
    await wrapper.get('button[aria-label="Rename evidence"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('input[aria-label="Rename evidence"]').exists()).toBe(false)

    // Allowed -> opens input; Escape cancels without emitting.
    mayRename.mockResolvedValueOnce(true)
    await wrapper.get('button[aria-label="Rename evidence"]').trigger('click')
    await flushPromises()
    const cancelInput = wrapper.get('input[aria-label="Rename evidence"]')
    await cancelInput.setValue('discarded')
    await cancelInput.trigger('keydown', { key: 'a' })
    await cancelInput.trigger('keydown', { key: 'Escape' })
    expect(wrapper.emitted('rename')).toBeUndefined()

    // Allowed -> Enter commits trimmed new name.
    mayRename.mockResolvedValueOnce(true)
    await wrapper.get('button[aria-label="Rename evidence"]').trigger('click')
    await flushPromises()
    const renameInput = wrapper.get('input[aria-label="Rename evidence"]')
    await renameInput.setValue('  collected-logs  ')
    await renameInput.trigger('keydown', { key: 'Enter' })
    expect(wrapper.emitted('rename')?.[0]).toEqual([2, 'collected-logs'])

    // Viewer role hides rename button and renders plain span.
    vi.spyOn(api.folders, 'getMyFolderRole').mockResolvedValueOnce('Viewer')
    await ensureRole(2)
    await nextTick()
    expect(wrapper.find('button[aria-label="Rename evidence"]').exists()).toBe(false)
  })

  it('ignores stale async mayRename results when navigating away during permission check', async () => {
    const router = makeRouter()
    await router.push('/folder/2')
    await router.isReady()

    const folderA = makeItem({ id: 2, kind: 'folder', name: 'evidence' })
    const folderB = makeItem({ id: 3, kind: 'folder', name: 'timeline' })
    let resolveRename!: (allowed: boolean) => void
    const mayRename = vi.fn(
      () =>
        new Promise<boolean>((resolve) => {
          resolveRename = resolve
        }),
    )

    const wrapper = mount(PathBar, {
      attachTo: document.body,
      props: { path: [folderA], mayRename },
      global: { plugins: [pinia, router, directives] },
    })
    wrappers.push(wrapper)

    // Trigger rename twice while pending -> only one mayRename check starts.
    const btn = wrapper.get('button[aria-label="Rename evidence"]')
    await btn.trigger('click')
    await btn.trigger('click')
    expect(mayRename).toHaveBeenCalledTimes(1)

    // Navigate to another folder before permission check settles.
    await router.push('/folder/3')
    await wrapper.setProps({ path: [folderB] })
    resolveRename(true)
    await flushPromises()

    expect(wrapper.find('input[aria-label^="Rename"]').exists()).toBe(false)
  })

  it('manages prompt focus, passes empty-line keys through, opens PromptResults on input, and handles two-step Escape', async () => {
    const router = makeRouter()
    await router.push('/folder/1/file/99')
    await router.isReady()

    const itemsStore = useItemsStore()
    const modalStore = useModalStore()
    const folder = makeItem({ id: 1, kind: 'folder', name: 'Case One' })
    const file = makeItem({ id: 99, kind: 'file', name: 'syslog.txt', parent: 1, size: 100 })
    itemsStore.upsertItems([folder, file])

    const wrapper = mount(PathBar, {
      attachTo: document.body,
      props: { path: [folder, file] },
      global: { plugins: [pinia, router, directives] },
    })
    wrappers.push(wrapper)

    const promptInput = wrapper.get('input[data-prompt]')
    // On a file route, prompt does NOT steal focus on arrival.
    expect(document.activeElement).not.toBe(promptInput.element)

    // Clicking bare bar background focuses the prompt input; triggerPrompt also focuses it.
    await wrapper.trigger('click')
    expect(document.activeElement).toBe(promptInput.element)
    ;(promptInput.element as HTMLInputElement).blur()
    modalStore.triggerPrompt()
    expect(document.activeElement).toBe(promptInput.element)

    // Empty line passes navigation keys (e.g. ArrowDown) and '?' through without stopping propagation,
    // and lets Cmd+, / Cmd+K bubble even when the prompt has text.
    let propagated = false
    const onBubble = () => {
      propagated = true
    }
    window.addEventListener('keydown', onBubble)
    promptInput.element.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }),
    )
    expect(propagated).toBe(true)

    propagated = false
    promptInput.element.dispatchEvent(new KeyboardEvent('keydown', { key: '?', bubbles: true }))
    expect(propagated).toBe(true)

    await promptInput.setValue('sys')
    propagated = false
    promptInput.element.dispatchEvent(
      new KeyboardEvent('keydown', { key: ',', metaKey: true, bubbles: true }),
    )
    expect(propagated).toBe(true)

    window.removeEventListener('keydown', onBubble)
    await promptInput.setValue('')

    // Typing opens PromptResults dropdown; ArrowDown moves active option; first Escape clears line; second Escape blurs.
    await promptInput.trigger('focus')
    await promptInput.setValue('sys')
    await nextTick()

    expect(wrapper.find('#prompt-results').exists()).toBe(true)
    await wrapper.get('[role="option"]').trigger('pointermove')
    await promptInput.trigger('keydown', { key: 'ArrowDown' })

    await promptInput.trigger('keydown', { key: 'Escape' })
    expect((promptInput.element as HTMLInputElement).value).toBe('')
    expect(document.activeElement).toBe(promptInput.element)

    await promptInput.trigger('keydown', { key: 'Escape' })
    expect(document.activeElement).not.toBe(promptInput.element)

    // Navigating to a folder outside the prompt does NOT auto-focus the prompt,
    // and blurs it if it was previously focused.
    await router.push('/folder/1')
    await flushPromises()
    await nextTick()
    expect(document.activeElement).not.toBe(promptInput.element)

    modalStore.triggerPrompt()
    expect(document.activeElement).toBe(promptInput.element)
    await router.push('/')
    await flushPromises()
    await nextTick()
    expect(document.activeElement).not.toBe(promptInput.element)

    // Query-only route updates (e.g. paging) leave focus where the operator put it.
    await router.replace('/?page=2')
    await flushPromises()
    await nextTick()
    expect(document.activeElement).not.toBe(promptInput.element)

    modalStore.triggerPrompt()
    expect(document.activeElement).toBe(promptInput.element)
    await router.replace('/?page=3')
    await flushPromises()
    await nextTick()
    expect(document.activeElement).toBe(promptInput.element)

    // Navigating to a folder from the prompt keeps focus in the prompt to chain `cd`.
    const evidence = makeItem({ id: 2, kind: 'folder', name: 'evidence', parent: 1 })
    itemsStore.upsertItems([folder, evidence, file])
    await promptInput.setValue('evidence')
    await nextTick()
    await promptInput.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    await nextTick()
    expect(router.currentRoute.value.path).toBe('/folder/2')
    expect(document.activeElement).toBe(promptInput.element)

    // Navigating from the prompt while a modal is active does not keep focus in the prompt.
    modalStore.openModal('settings')
    await promptInput.setValue('..')
    await nextTick()
    expect(document.activeElement).toBe(promptInput.element)
    await promptInput.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    await nextTick()
    expect(router.currentRoute.value.path).toBe('/folder/1')
    expect(document.activeElement).not.toBe(promptInput.element)
    modalStore.closeAllModals()

    // Empty result list omits aria-activedescendant instead of pointing at a missing element.
    await promptInput.trigger('focus')
    await promptInput.setValue('zzz-no-match')
    await nextTick()
    expect(promptInput.attributes('aria-activedescendant')).toBeUndefined()
  })

  it('does not auto-focus on folder mount, carries prompt focus across view changes, and skips file routes', async () => {
    const itemsStore = useItemsStore()
    const folder = makeItem({ id: 1, kind: 'folder', name: 'Case One' })
    const file = makeItem({ id: 99, kind: 'file', name: 'syslog.txt', parent: 1, size: 100 })
    itemsStore.upsertItems([folder, file])

    const FolderRoute = defineComponent({
      components: { PathBar },
      setup: () => ({ path: [folder] }),
      template: '<PathBar :path="path" />',
    })
    const FileRoute = defineComponent({
      components: { PathBar },
      setup: () => ({ path: [folder, file] }),
      template: '<PathBar :path="path" />',
    })
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', name: 'home', component: FolderRoute },
        { path: '/folder/:id', name: 'folder', component: FolderRoute },
        { path: '/folder/:folderId/file/:fileId', name: 'file', component: FileRoute },
      ],
    })
    await router.push('/folder/1')
    await router.isReady()

    // Fresh folder mount leaves the prompt unfocused with its static placeholder visible.
    const host = mount(
      defineComponent({
        components: { RouterView },
        template: '<RouterView />',
      }),
      {
        attachTo: document.body,
        global: { plugins: [pinia, router, directives] },
      },
    )
    wrappers.push(host)

    const folderInput = host.get('input[data-prompt]')
    expect(document.activeElement).not.toBe(folderInput.element)
    expect(folderInput.attributes('placeholder')).toBe('cd, or type to find…')

    // Opening a file from the prompt does NOT carry focus onto the file page.
    await folderInput.trigger('focus')
    await folderInput.setValue('syslog')
    await nextTick()
    await folderInput.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    await nextTick()
    expect(router.currentRoute.value.path).toBe('/folder/1/file/99')
    const fileInput = host.get('input[data-prompt]')
    expect(document.activeElement).not.toBe(fileInput.element)

    // Going back to the folder with `..` from the file's prompt carries focus into the new PathBar.
    await fileInput.trigger('focus')
    await fileInput.setValue('..')
    await nextTick()
    await fileInput.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    await nextTick()
    expect(router.currentRoute.value.path).toBe('/folder/1')
    expect(document.activeElement).toBe(host.get('input[data-prompt]').element)
  })
})
