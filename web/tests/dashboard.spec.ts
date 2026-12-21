import { expect, test } from '@playwright/test'

test('full workspace onboarding, workflow canvas, dry-run trace, live transcript, and mobile layout', async ({
  page,
}) => {
  const errors: string[] = []
  page.on('pageerror', (err) => errors.push(err.message))

  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/')
  await expect(page).toHaveTitle('Vigil')

  // 1. Empty workspace welcome + Setup guide checklist
  await expect(page.getByRole('heading', { name: 'Create your first workflow' })).toBeVisible()
  await page.getByRole('button', { name: 'Setup guide' }).click()
  await expect(page.getByRole('dialog')).toBeVisible()
  await expect(page.getByText('Connect a source')).toBeVisible()
  await page.getByRole('button', { name: 'Close' }).click()

  // 2. Connect GitHub via schema-driven Sources modal (inline secret, multiselect chips, Test, Save)
  await page.getByRole('button', { name: 'Connect source' }).click()
  await expect(page.getByRole('heading', { name: 'Sources' })).toBeVisible()
  await page.getByRole('button', { name: /GitHub/ }).click()

  const sourceDialog = page.getByRole('dialog')
  await expect(sourceDialog).toBeVisible()
  // Sticky footer Save button must stay visible in viewport
  await expect(sourceDialog.getByRole('button', { name: 'Save source' })).toBeInViewport()

  // Toggle "Enable source" and toggle a notification reason chip
  await sourceDialog.getByRole('switch', { name: 'Enable source' }).click()
  const assignChip = sourceDialog.getByRole('button', { name: 'Assigned' })
  await expect(assignChip).toBeVisible()
  await assignChip.click()

  // Save GITHUB_TOKEN inline via SecretLinkCard
  await sourceDialog.getByRole('button', { name: 'Set value' }).click()
  const secretDialog = page.getByRole('dialog').last()
  await secretDialog.getByLabel('Secret value').fill('ghp_testtoken1234567890')
  await secretDialog.getByRole('button', { name: 'Save secret' }).click()
  await expect(sourceDialog.getByText('Saved locally')).toBeVisible()

  // Test connection offline via fake doctor
  await sourceDialog.getByRole('button', { name: 'Test connection' }).click()
  await expect(sourceDialog.getByText('Connected as @demo')).toBeVisible()

  await sourceDialog.getByRole('button', { name: 'Save source' }).click()
  await expect(page.getByText('Enabled')).toBeVisible()

  // Poll now -> should collect 1 GitHub item into Inbox
  await page.getByRole('button', { name: 'Poll now' }).first().click()
  await expect(page.getByRole('link', { name: /Inbox/ }).getByText('1')).toBeVisible({
    timeout: 5000,
  })

  // 3. Add a Decision model profile with sticky footer visible and load provider models
  await page.getByRole('link', { name: 'Models' }).click()
  await expect(page.getByRole('heading', { name: 'Models' })).toBeVisible()
  // Verify installed harness detection on Models page
  await expect(page.getByText('Installed').first()).toBeVisible()
  await expect(page.getByText('Not found').first()).toBeVisible()

  await page.getByRole('button', { name: 'Add model' }).click()
  const modelDialog = page.getByRole('dialog')
  await expect(modelDialog).toBeVisible()
  await expect(modelDialog.getByRole('button', { name: 'Save model' })).toBeInViewport()

  // Save GEMINI_API_KEY inline
  await modelDialog.getByRole('button', { name: 'Set value' }).click()
  const gemSecret = page.getByRole('dialog').last()
  await gemSecret.getByLabel('Secret value').fill('AIzaTestKey1234567890abcdef')
  await gemSecret.getByRole('button', { name: 'Save secret' }).click()
  await expect(modelDialog.getByText('Saved locally')).toBeVisible()

  // Load models dynamically from mocked provider catalog
  await modelDialog.getByRole('button', { name: 'Load models' }).click()
  await expect(modelDialog.getByLabel('Available models')).toBeVisible()
  await modelDialog.getByLabel('Available models').selectOption('gemini-decision-2')
  await modelDialog.getByLabel('Profile name').fill('Gemini Fast')
  await modelDialog.getByRole('button', { name: 'Save model' }).click()
  await expect(page.getByText('Gemini Fast')).toBeVisible()

  // 4. Create a multi-step workflow: Condition -> Decision (3-way fork!) -> Agent -> Wait
  await page.getByRole('link', { name: 'Workflows' }).click()
  await page.getByRole('button', { name: 'New workflow' }).last().click()
  const newFlowDialog = page.getByRole('dialog')
  await newFlowDialog.getByLabel('Workflow name').fill('PR Triage')
  await newFlowDialog.getByRole('button', { name: 'Create workflow' }).click()

  // Step 1: Condition with field mapping
  await page.getByRole('button', { name: /Condition/ }).click()
  await page.getByRole('button', { name: 'Add mapping' }).click()
  await expect(page.getByLabel('Mapping variable')).toHaveValue('message')

  // Step 2: Decision with Choice question (3 branches -> N-way fork on canvas!)
  await page.locator('button.add-step').click()
  await page.getByRole('button', { name: /Decision/ }).click()
  await page.getByRole('button', { name: 'Add question' }).click()
  await page.getByLabel('Save answer as').fill('route')
  await page.getByLabel('Answer type').selectOption('choice')
  await page.getByLabel('Question').fill('How should we handle this item?')
  // Fill 3 choice rows so we can route 3 ways
  const keyInputs = page.getByLabel('Key', { exact: true })
  const descInputs = page.getByLabel('Description', { exact: true })
  await keyInputs.nth(0).fill('fix')
  await descInputs.nth(0).fill('Needs an agent draft')
  await keyInputs.nth(1).fill('ignore')
  await descInputs.nth(1).fill('No action required')
  await page.getByRole('button', { name: 'Add option' }).click()
  await keyInputs.nth(2).fill('review')
  await descInputs.nth(2).fill('Escalate for manual review')

  // Add 3 routes on Decision step to exercise N-way branching on the canvas
  await page.getByRole('button', { name: /^Routes/ }).click()
  await page.getByRole('button', { name: 'Add route' }).click()
  await page.getByLabel('If').selectOption('vars.route')
  await page.getByLabel('Compare with').selectOption('ignore')
  await page.getByLabel('Then').selectOption('exit')

  await page.getByRole('button', { name: 'Add route' }).click()
  await page.getByLabel('If').selectOption('vars.route')
  await page.getByLabel('Compare with').selectOption('review')
  await page.getByLabel('Then').selectOption('pause')

  await page.getByRole('button', { name: 'Add route' }).click()
  await page.getByLabel('If').selectOption('always')
  await page.getByLabel('Then').selectOption('next')

  // Step 3: Agent step — adding it activates the 3-way fork on canvas!
  await page.locator('button.add-step').click()
  await page.getByRole('button', { name: /Agent/ }).click()
  // Verify N-way fork (3 lanes!) renders cleanly on the canvas
  await expect(page.locator('.fork .lane')).toHaveCount(3)

  // Test uninstalled harness warning first, then installed codex catalog
  await page.getByLabel('Agent harness').selectOption('claude')
  await expect(page.getByText(/is not installed on PATH yet/)).toBeVisible()

  // Save with uninstalled harness succeeds with a non-blocking warning toast!
  await page.getByRole('button', { name: /^Save/ }).click()
  await expect(page.getByText(/Saved with warning/)).toBeVisible()

  // Switch to installed Codex harness and pick dynamic catalog model & effort
  await page.getByLabel('Agent harness').selectOption('codex')
  await expect(page.getByText('Installed locally')).toBeVisible()
  await expect(page.getByLabel('Agent model')).toBeVisible()
  await page.getByLabel('Agent model').selectOption('model-from-cli')
  await page.getByLabel('Reasoning effort').selectOption('high')

  // Step 4: Wait step (manual review gate)
  await page.locator('button.add-step').click()
  await page.getByRole('dialog').getByRole('button', { name: /Wait/ }).click()

  // Save updated workflow with Ctrl+S keyboard shortcut
  await page.keyboard.press('Control+s')
  await expect(page.getByText('Workflow saved')).toBeVisible()

  // 5. Full workflow dry-run Trace preview in inspector Preview tab
  await page.getByRole('button', { name: 'Preview' }).click()
  await expect(page.getByRole('tab', { name: 'Trace workflow' })).toHaveAttribute(
    'aria-selected',
    'true',
  )
  await page.getByRole('button', { name: 'Trace workflow' }).click()
  await expect(page.getByText(/Outcome ·/)).toBeVisible()
  await expect(page.locator('.trace-card')).toHaveCount(4)

  // 6. Run workflow on the polled Inbox item and inspect live conclave-reader Agent Transcript!
  await page.getByRole('link', { name: /Inbox/ }).click()
  await page.getByRole('option', { name: /Please review this change/ }).click()
  await expect(page.getByRole('heading', { name: 'Please review this change' })).toBeVisible()
  await page.getByRole('button', { name: 'Run workflow' }).click()

  // Run executes Condition -> Decision -> Agent -> pauses at Wait (manual review)
  await expect(page.getByText('Waiting review').first()).toBeVisible({ timeout: 5000 })

  // Click Step 3 (Agent) to inspect its rich conclave-reader transcript
  await page.getByRole('button', { name: /^3\. Agent/ }).click()
  await expect(page.getByRole('heading', { name: 'Agent transcript' })).toBeVisible()
  // Token & cost meta bar
  await expect(page.locator('.tr-meta-bar')).toContainText('$0.012')
  // Collapsible thought block
  const thoughtBtn = page.locator('.tr-thought-head')
  await expect(thoughtBtn).toBeVisible()
  await thoughtBtn.click()
  await expect(page.locator('.tr-thought-body')).toContainText('Inspecting middleware config')

  // Folded consecutive tool streak (5 tools -> 3 hidden + 2 visible)
  const foldBar = page.locator('.tr-fold-bar')
  await expect(foldBar).toContainText('3 earlier tools')
  await foldBar.click()
  await expect(page.locator('.tr-tool')).toHaveCount(5)

  // Expand the Edit tool row and verify unified diff lines (+ and -)
  const editTool = page.locator('.tr-tool-head', { hasText: 'Edit' })
  await expect(editTool).toContainText('+1')
  await expect(editTool).toContainText('-1')
  await editTool.click()
  await expect(page.locator('.tr-diff-line.add')).toContainText("object-src 'none'")
  await expect(page.locator('.tr-diff-line.del')).toContainText("default-src 'self'")

  // Assistant prose message
  await expect(page.locator('.tr-message')).toContainText('Verified the CSP policy')

  // Finish the Wait review step -> run completes & Inbox item becomes Done (active count -> 0)
  await page.getByRole('button', { name: 'Finish review' }).click()
  await expect(page.getByText('Completed').first()).toBeVisible({ timeout: 5000 })

  // Inbox should now be clear (active inbox count removed) and All items shows Done
  await page.getByRole('link', { name: 'Inbox' }).click()
  await expect(page.getByText('Your inbox is clear')).toBeVisible()
  await page.getByRole('button', { name: 'Show all items' }).click()
  await expect(page.getByRole('option', { name: /Please review this change/ })).toBeVisible()

  // 7. Theme switching (sidebar quick toggle + persistence + Settings Appearance control)
  await page.getByRole('button', { name: 'Switch to dark theme' }).click()
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
  await page.reload()
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
  await page.getByRole('link', { name: 'Settings' }).click()
  await page.getByRole('radio', { name: 'Light' }).click()
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light')
  await page.getByRole('radio', { name: 'Dark' }).click()
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')

  // Verify official Azure DevOps icon renders on Sources page
  await page.getByRole('link', { name: 'Sources' }).click()
  await expect(page.locator('svg[aria-label="Azure DevOps"]')).toHaveAttribute(
    'viewBox',
    '0 0 18 18',
  )

  // 8. Mobile viewport (390x844): hamburger sidebar toggle & zero horizontal overflow
  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('button', { name: 'Toggle sidebar' }).click()
  await page.getByRole('link', { name: 'Workflows' }).click()
  await expect(page.locator('.canvas')).toBeVisible()
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth + 2,
  )
  expect(overflow).toBe(false)

  expect(errors).toEqual([])
})

test('inbox quick actions, undo toast, detail status switcher, settling dispatch, and multi-select', async ({
  page,
}) => {
  const errors: string[] = []
  page.on('pageerror', (err) => errors.push(err.message))

  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/#sources')

  // Enable Slack source (with debounce setting visible) and poll 4 fixture items (including failed & settling)
  await page.getByRole('button', { name: /Slack/ }).click()
  const slackDialog = page.getByRole('dialog')
  await expect(slackDialog).toBeVisible()
  await expect(slackDialog.getByLabel('Group follow-ups for (seconds)')).toBeVisible()
  await slackDialog.getByRole('switch', { name: 'Enable source' }).click()
  await slackDialog.getByRole('button', { name: 'Save source' }).click()

  await page.getByRole('button', { name: 'Poll now' }).first().click()
  await expect(page.getByRole('link', { name: /Inbox/ }).getByText('4')).toBeVisible({
    timeout: 5000,
  })

  await page.getByRole('link', { name: /Inbox/ }).click()
  const listbox = page.getByRole('listbox', { name: 'Inbox items' })
  const options = listbox.getByRole('option')
  await expect(options).toHaveCount(4)

  // Failed item appears inside Active Inbox with Failed badge; settling burst item shows Grouping + 2 msgs
  const failedRow = listbox.getByRole('option', { name: /Webhook signature mismatch/ })
  await expect(failedRow).toContainText('Failed')
  const burstRow = listbox.getByRole('option', { name: /Can we pause rollout\?/ })
  await expect(burstRow).toContainText('2 msgs')
  await expect(burstRow).toContainText(/Grouping/)

  // 1. Hover quick-actions on row + Undo toast restores previous status
  const opsRow = listbox.getByRole('option', { name: /Deploy window confirmation/ })
  await opsRow.hover()
  await opsRow.getByRole('button', { name: 'Mark done' }).click()
  await expect(listbox.getByRole('option', { name: /Deploy window confirmation/ })).toHaveCount(0)
  const undoBtn = page.getByRole('button', { name: 'Undo' })
  await expect(undoBtn).toBeVisible()
  await undoBtn.click()
  await expect(listbox.getByRole('option', { name: /Deploy window confirmation/ })).toBeVisible()

  // 2. Dispatch now quick-action releases settling item immediately
  await burstRow.hover()
  await burstRow.getByRole('button', { name: 'Dispatch now' }).click()
  await expect(burstRow).toContainText('Pending')

  // 3. Detail view: Prior conversation accordion + 4-button status switcher
  await listbox.getByRole('option', { name: /Auth callback retry loop/ }).click()
  await expect(page.getByRole('heading', { name: 'Auth callback retry loop' })).toBeVisible()
  await expect(page.getByText(/Prior conversation/)).toBeVisible()
  const switcher = page.getByRole('group', { name: 'Item status' })
  await expect(switcher.getByRole('button')).toHaveCount(4)
  await switcher.getByRole('button', { name: 'Review' }).click()
  await expect(switcher.getByRole('button', { name: 'Review' })).toHaveAttribute(
    'aria-pressed',
    'true',
  )
  await switcher.getByRole('button', { name: 'Pending' }).click()

  // 4. Failed item detail shows Retry banner & recovers cleanly to Pending
  await failedRow.click()
  await expect(page.getByText('Decision model rate limited')).toBeVisible()
  await page.getByRole('button', { name: 'Retry' }).first().click()
  await expect(failedRow).toContainText('Pending')

  // Return to pure list view for multi-select interactions
  await page.getByRole('button', { name: 'Back to inbox' }).click()

  // 5. Multi-select via Ctrl+Click -> bulk bar shows 2 selected -> Escape clears
  await options.nth(0).click({ modifiers: ['Control'] })
  await options.nth(2).click({ modifiers: ['Control'] })
  const bulkBar = page.getByRole('toolbar', { name: 'Bulk actions' })
  await expect(bulkBar).toContainText('2 selected')
  await page.keyboard.press('Escape')
  await expect(bulkBar).toHaveCount(0)

  // 6. Multi-select via Shift+Click range selection -> 3 selected -> Escape clears
  await options.nth(0).click({ modifiers: ['Control'] })
  await options.nth(2).click({ modifiers: ['Shift'] })
  await expect(bulkBar).toContainText('3 selected')
  await page.keyboard.press('Escape')
  await expect(bulkBar).toHaveCount(0)

  // 7. Multi-select via selected + Shift+ArrowDown / Shift+ArrowUp
  await options.nth(0).click({ modifiers: ['Control'] })
  await expect(bulkBar).toContainText('1 selected')
  await page.keyboard.press('Shift+ArrowDown')
  await page.keyboard.press('Shift+ArrowDown')
  await expect(bulkBar).toContainText('3 selected')
  await page.keyboard.press('Shift+ArrowUp')
  await expect(bulkBar).toContainText('2 selected')

  await page.keyboard.press('Escape')
  await expect(bulkBar).toHaveCount(0)

  // 8. Multi-select via long-press (hold pointerdown >= 450ms) without opening detail
  const box = await options.nth(1).boundingBox()
  expect(box).not.toBeNull()
  if (box) {
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
    await page.mouse.down()
    await page.waitForTimeout(480)
    await page.mouse.up()
  }
  await expect(bulkBar).toContainText('1 selected')
  await expect(page.locator('.detail')).toHaveCount(0)

  // Bulk mark Done + verify count decreases from 4 to 3
  await bulkBar.getByRole('button', { name: 'Done' }).click()
  await expect(options).toHaveCount(3)

  // Verify Wait step refresh toggle appears when switched to delay mode
  await page.getByRole('link', { name: 'Workflows' }).click()
  await page.getByRole('button', { name: /^Wait Wait for review/ }).click()
  await page.getByLabel('Resume when').selectOption('delay')
  const refreshToggle = page.getByRole('switch', {
    name: 'Refresh conversation messages when wait finishes',
  })
  await expect(refreshToggle).toBeVisible()
  await refreshToggle.click()
  await expect(refreshToggle).toBeChecked()

  expect(errors).toEqual([])
})

test('Vigil messages, parallel actions, a selective wait and a dry-run delivery', async ({
  page,
}) => {
  const errors: string[] = []
  page.on('pageerror', (err) => errors.push(err.message))
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/#sources')
  await page.getByRole('button', { name: /Vigil messages/ }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByLabel('Listen on IP')).toHaveValue('127.0.0.1')
  await dialog.getByRole('switch', { name: 'Require a shared token' }).click()
  await dialog.getByRole('button', { name: 'Set value' }).click()
  const secret = page.getByRole('dialog').last()
  await secret.getByLabel('Secret value').fill('local-test-token')
  await secret.getByRole('button', { name: 'Save secret' }).click()
  await dialog.getByRole('button', { name: 'Check settings' }).click()
  await expect(dialog.getByText(/Valid receiver settings/)).toBeVisible()
  await dialog.getByRole('button', { name: 'Save source' }).click()
  await expect(dialog).toHaveCount(0)

  await page.goto('/#workflows/new')
  await dialog.getByLabel('Workflow name').fill('Message review')
  await dialog.getByRole('button', { name: 'Create workflow' }).click()
  await dialog.getByRole('button', { name: /^Agent/ }).click()
  await page.getByLabel('Step name').fill('Review')
  await page.getByLabel('Agent harness').selectOption('codex')
  await page.getByLabel('Input source').selectOption({ label: 'Incoming message text' })
  await page.getByRole('button', { name: 'Options for Review' }).click()
  await dialog.getByRole('button', { name: 'Add parallel step' }).click()
  await dialog.getByRole('button', { name: /^Shell/ }).click()
  await page.getByLabel('Step name').fill('Check')
  await page.getByLabel('Shell', { exact: true }).selectOption('bash')
  const command = page.getByLabel('Command', { exact: true })
  await command.fill("printf '%s' ")
  await page.getByRole('button', { name: 'Insert variable' }).click()
  await page.getByRole('button', { name: 'event.title', exact: true }).click()
  await expect(command).toHaveValue("printf '%s' {{ event.title | shellquote }}")
  await page.getByLabel('Standard input source').selectOption({ label: 'Incoming message text' })
  await page.getByText('Advanced settings', { exact: true }).click()
  await page.getByLabel('Timeout in seconds').fill('20')
  await expect(page.locator('.parallel-actions .node')).toHaveCount(2)
  await expect(page.locator('.parallel-group')).toContainText('Add parallel')
  await page.locator('button.add-step').click()
  await dialog.getByRole('button', { name: /^Wait/ }).click()
  await expect(page.getByLabel('Resume when')).toHaveValue('join')
  await page.getByLabel('Wait for', { exact: true }).selectOption('selected')
  await page.getByRole('button', { name: 'Check', exact: true }).click()
  await expect(page.getByText('Wait for Review', { exact: true })).toBeVisible()
  await expect(page.locator('.parallel-group')).toContainText('Wait for 1 of 2')
  // Un-backgrounding Review leaves a removable Unavailable chip instead of trapping Save.
  await page.getByRole('button', { name: /^Review / }).click()
  await page.getByLabel('When to continue').selectOption('finished')
  await page.getByRole('button', { name: /^Wait / }).click()
  await expect(page.getByRole('button', { name: 'Review · Unavailable' })).toBeVisible()
  await page.getByRole('button', { name: 'Review · Unavailable' }).click()
  await expect(page.getByRole('button', { name: 'Review · Unavailable' })).toHaveCount(0)
  await page.getByRole('button', { name: /^Review / }).click()
  await page.getByLabel('When to continue').selectOption('now')
  await page.getByRole('button', { name: /^Wait / }).click()
  await page.getByLabel('Wait for', { exact: true }).selectOption('all')
  await page.getByRole('button', { name: /^Routes/ }).click()
  await page.getByRole('button', { name: 'Add route' }).click()
  await page.getByLabel('If').selectOption({ label: 'Check · Exit code' })
  await page.getByLabel('Compare with').fill('0')
  await page.locator('button.add-step').click()
  await dialog.getByRole('button', { name: /^Send message/ }).click()
  await page.getByLabel('Receiving Vigil').fill('192.0.2.10:8789')
  await page.getByLabel('Receiving Vigil').blur()
  await expect(page.getByLabel('Receiving Vigil')).toHaveValue('192.0.2.10')
  await expect(page.locator('.node-main').filter({ hasText: 'Send message' })).toContainText(
    'To 192.0.2.10 · 8789',
  )
  await page.getByLabel('Shared token').selectOption('@new')
  const peerSecret = page.getByRole('dialog').last()
  await peerSecret.getByLabel('Variable name').fill('PEER_TOKEN')
  await peerSecret.getByLabel('Secret value').fill('peer-secret-value')
  await peerSecret.getByRole('button', { name: 'Save secret' }).click()
  await expect(page.getByLabel('Shared token')).toHaveValue('PEER_TOKEN')
  await page.getByLabel('Message source').selectOption({ label: 'Output · Review' })
  await page.getByRole('button', { name: /^Save/ }).click()
  await expect(page.getByText('Workflow saved')).toBeVisible()
  await page.reload()
  await page.locator('.node-main').filter({ hasText: 'Send message' }).click()
  await expect(page.getByLabel('Receiving Vigil')).toHaveValue('192.0.2.10')
  await expect(page.getByLabel('Shared token')).toHaveValue('PEER_TOKEN')
  await page.getByRole('button', { name: 'Preview' }).click()
  await page.getByLabel('Sample source').selectOption('vigil')
  await page.getByLabel('Sample message', { exact: true }).fill('Two words')
  await page.getByText('Simulated step outputs').click()
  await page.getByLabel('Review', { exact: true }).fill('Reviewed successfully')
  await page.getByLabel('Check', { exact: true }).fill('Checked')
  await page.getByRole('button', { name: 'Trace workflow' }).click()
  await expect(page.locator('.trace-card')).toHaveCount(4)
  await expect(page.locator('.trace-card').nth(1)).toContainText("printf '%s' 'Two words'")
  await expect(page.locator('.trace-card').nth(1)).toContainText('bash · 20s')
  await expect(page.locator('.trace-card').nth(2)).toContainText('Wait for Review, Check')
  await page.getByText('Collected output').click()
  await expect(page.locator('.trace-card').nth(2).locator('pre')).toHaveText(
    '## Review\nReviewed successfully\n\n## Check\nChecked',
  )
  await expect(page.locator('.trace-card').last()).toContainText('Reviewed successfully')
  await page.getByLabel('Check · Exit code').fill('7')
  await page.getByRole('button', { name: 'Trace workflow' }).click()
  await expect(page.locator('.trace-card')).toHaveCount(3)
  await expect(page.locator('.trace-card').last()).toContainText('Background steps failed')
  expect(errors).toEqual([])
})
