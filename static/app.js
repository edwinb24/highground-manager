'use strict'

const COLUMNS = [
    {status: 'todo', title: 'To Do'},
    {status: 'development', title: 'In Development'},
    {status: 'review', title: 'Reviewing'},
    {status: 'done', title: 'Done'},
]
const VIEWS = {
    backlog: {eyebrow: 'Planning', title: 'Backlog'},
    dashboard: {eyebrow: 'Sprint', title: 'Dashboard'},
    archive: {eyebrow: 'History', title: 'Done Archive'},
    canceled: {eyebrow: 'History', title: 'Canceled'},
    metrics: {eyebrow: 'Insights', title: 'Metrics'},
}
// The view that opens when the address names none.
const DEFAULT_VIEW = 'dashboard'
const SIZES = {tiny: 'Tiny', small: 'Small', medium: 'Medium', large: 'Large'}
const REVIEWERS = {human: {emoji: '🧑', name: 'Human'}, robot: {emoji: '🤖', name: 'Robot'}}
const STATUS_NAMES = {backlog: 'Backlog', todo: 'To Do', development: 'In Development', review: 'Reviewing', done: 'Done', archived: 'Done Archive', canceled: 'Canceled'}
// A blocker stops blocking once it reaches one of these statuses. A canceled task is no longer needed.
const FINISHED_STATUSES = ['done', 'archived', 'canceled']
const ARCHIVE_DAYS = 7
const DAY_MS = 24 * 60 * 60 * 1000

const state = {board: {projects: [], repos: [], workTypes: [], tasks: [], settings: {repoColors: {}, reviewerBySize: {}}}, view: DEFAULT_VIEW, lastBoardView: DEFAULT_VIEW, editing: null, editable: false}
const EMPTY_FILTERS = {text: '', project: '', repo: '', type: '', size: ''}
const filters = {...EMPTY_FILTERS}

const $ = selector => document.querySelector(selector)
const element = (tag, attributes = {}, ...children) => {
    const node = document.createElement(tag)
    for (const [key, value] of Object.entries(attributes)) {
        if (key === 'class') node.className = value
        else if (key.startsWith('on')) node.addEventListener(key.slice(2), value)
        else if (value !== undefined && value !== null && value !== false) node.setAttribute(key, value)
    }
    for (const child of children.flat()) {
        if (child !== null && child !== undefined && child !== false) {
            node.append(child instanceof Node ? child : document.createTextNode(child))
        }
    }
    return node
}

// ---------- API ----------
async function api(method, path, body) {
    const response = await fetch(`/api/${path}`, {
        method,
        headers: body ? {'Content-Type': 'application/json'} : {},
        body: body ? JSON.stringify(body) : undefined,
    })
    const data = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`)
    return data
}

async function loadBoard() {
    try {
        state.board = {...state.board, ...await api('GET', 'board')}
    } catch (error) {
        toast(`Could not load the board: ${error.message}`)
    }
    state.loaded = true
    render()
    openLinkedTask()
}

async function updateTask(id, changes, message) {
    try {
        await api('PATCH', `tasks/${encodeURIComponent(id)}`, changes)
        if (message) toast(message)
    } catch (error) {
        toast(error.message)
    }
    await loadBoard()
}

// ---------- Helpers ----------
const HUES = [25, 205, 280, 150, 340, 48, 230, 175, 310, 95, 5, 260]
const KNOWN_HUES = {Frontend: 205, Backend: 280, Database: 175, DevOps: 25, Testing: 150, Design: 330, Documentation: 48}

function hueFor(name = '') {
    if (KNOWN_HUES[name] !== undefined) return KNOWN_HUES[name]
    let hash = 0
    for (const character of name) hash = (hash * 31 + character.codePointAt(0)) >>> 0
    return HUES[hash % HUES.length]
}

const hueStyle = name => `--hue: ${hueFor(name)}`

const PROJECT_HUES = [205, 25, 150, 280, 340, 48, 175, 230, 95, 310, 5, 260]

function projectHueStyle(project) {
    const index = state.board.projects.indexOf(project)
    return `--hue: ${index < 0 ? 0 : PROJECT_HUES[index % PROJECT_HUES.length]}`
}

// The repo's label and the bar on the left of a dashboard card share this color. White text must be readable on it
// (contrast 4.5). A repo without a color in the settings gets one from its name.
const NO_REPO_COLOR = '#8a8088'

function repoColorStyle(repo) {
    const color = repo ? state.board.settings.repoColors[repo] ?? `hsl(${hueFor(repo)} 55% 32%)` : NO_REPO_COLOR
    return `--repo-color: ${color}`
}

// Task titles are shown with a capital on each word. The stored title stays as it is, and so do
// repo names and words that aren't plain lowercase, such as "next/font", "main.tsx" or "iPhone".
const PLAIN_WORD = /^["'(]*[a-z][a-z'’-]*[.,:;!?)"']*$/
const titleCase = text => (text ?? '').split(' ')
    .map(word => PLAIN_WORD.test(word) && !state.board.repos.some(repo => word.includes(repo)) ? word.replace(/[a-z]/, letter => letter.toUpperCase()) : word)
    .join(' ')

// A task that a person does has stripes in the color of its repo.
const humanTaskClass = task => task.doneBy === 'human' ? ' humanTask' : ''

const byOrder = (a, b) => (a.order ?? 0) - (b.order ?? 0)
const sortNames = list => [...list].sort((a, b) => a.localeCompare(b, undefined, {sensitivity: 'base'}))

function matchesFilters(task) {
    if (filters.project && task.project !== filters.project) return false
    if (filters.repo && task.repo !== filters.repo) return false
    if (filters.type && !(task.workTypes || []).includes(filters.type)) return false
    if (filters.size === 'none' && task.size) return false
    if (filters.size && filters.size !== 'none' && task.size !== filters.size) return false
    if (filters.text) {
        const haystack = [task.id, task.code, task.title, task.description, task.successCriteria, task.tests, task.prLink,
            task.project, task.repo, task.size, ...(task.workTypes || [])]
            .join(' ').toLowerCase()
        if (!haystack.includes(filters.text.toLowerCase())) return false
    }
    return true
}

// The column of a task on the dashboard. A canceled task stays in Done as long as a done task does.
function columnOf(task) {
    if (task.status !== 'canceled') return task.status
    return daysInDone(task) > 0 ? 'done' : null
}

function tasksWith(status) {
    return state.board.tasks.filter(task => task.status === status && matchesFilters(task))
}

function groupByProject(tasks) {
    const groups = new Map()
    for (const task of tasks) {
        const key = task.project || 'No project'
        if (!groups.has(key)) groups.set(key, [])
        groups.get(key).push(task)
    }
    return [...groups.entries()].sort(([a], [b]) => {
        if (a === 'No project') return 1
        if (b === 'No project') return -1
        return a.localeCompare(b)
    })
}

function formatDate(iso) {
    if (!iso) return ''
    return new Date(iso).toLocaleDateString(undefined, {month: 'short', day: 'numeric', year: 'numeric'})
}

// The days that a done or canceled task still stays in the Done column.
function daysInDone(task) {
    const closedAt = task.status === 'canceled' ? task.canceledAt : task.doneAt
    if (!closedAt) return ARCHIVE_DAYS
    const remaining = ARCHIVE_DAYS * DAY_MS - (Date.now() - new Date(closedAt).getTime())
    return Math.max(0, Math.ceil(remaining / DAY_MS))
}

function sizeTag(task) {
    if (!SIZES[task.size]) return null
    return element('span', {class: `tag size size-${task.size}`, title: 'Size'}, SIZES[task.size])
}

function reviewerTag(task) {
    const reviewer = REVIEWERS[task.reviewedBy]
    if (!reviewer) return null
    const label = `Reviewed by: ${reviewer.name}`
    return element('span', {class: 'reviewer', title: label, role: 'img', 'aria-label': label}, reviewer.emoji)
}

function repoTag(task) {
    return task.repo ? element('span', {class: 'tag repo', title: 'Repo', style: repoColorStyle(task.repo)}, task.repo) : null
}

// Each task's code: the first letter of its repo and its number (B10), or a number only without one repo.
const codeLabel = task => task.code ? element('span', {class: 'taskCode'}, task.code) : null
const codedTitle = task => task.code ? `${task.code} ${titleCase(task.title)}` : titleCase(task.title)

// The codes of the blockers that are not Done yet, such as ["B3", "B4"].
function openBlockerCodes(task) {
    return (task.blockedBy || [])
        .map(id => state.board.tasks.find(item => item.id === id))
        .filter(blocker => blocker && !FINISHED_STATUSES.includes(blocker.status))
        .map(blocker => blocker.code || blocker.id)
}

// Dashboard cards: 🚫 and the codes of the open blockers.
function cardBlockers(task) {
    const codes = openBlockerCodes(task)
    if (!codes.length) return null
    const label = `Blocked by ${codes.join(', ')}`
    return element('div', {class: 'cardBlockers', title: label, 'aria-label': label},
        element('span', {class: 'cardBlockersIcon', 'aria-hidden': 'true'}, '🚫'),
        element('span', {class: 'cardBlockersCodes', 'aria-hidden': 'true'}, codes.join(', ')),
    )
}

// The server sets "blocked" while one or more of the task's blockers is not Done.
function blockedTag(task) {
    if (!task.blocked) return null
    return element('span', {class: 'tagBlocked', title: 'A task it depends on is not done yet'}, 'Blocked')
}

const canceledTag = task => task.status === 'canceled' ? element('span', {class: 'tagCanceled'}, 'Canceled') : null

// Dashboard cards show the size and the reviewer at the top and the repo at the bottom instead.
function tagList(task, {onCard = false} = {}) {
    return element('div', {class: 'tags'},
        onCard ? canceledTag(task) : blockedTag(task),
        onCard ? null : sizeTag(task),
        onCard ? null : reviewerTag(task),
        onCard ? null : repoTag(task),
        (task.workTypes || []).map(type => element('span', {class: 'tag type', title: 'Work type', style: hueStyle(type)}, type)),
    )
}

function prLink(task) {
    if (!/^https?:\/\//i.test(task.prLink || '')) return null
    const number = task.prLink.match(/\/pull\/(\d+)/)?.[1]
    return element('a', {
        class: 'pr-link', href: task.prLink, target: '_blank', rel: 'noopener noreferrer', title: task.prLink,
        onclick: event => event.stopPropagation(),
    }, number ? `PR ${number} ↗` : 'PR ↗')
}

const taskLink = id => `${location.origin}/#task/${id}`

function emptyMessage(text) {
    return element('p', {class: 'empty'}, text)
}

// ---------- Views ----------
function renderList(container, tasks, {emptyText, metaFor, actionsFor}) {
    container.replaceChildren()
    if (!tasks.length) {
        container.append(emptyMessage(emptyText))
        return
    }
    for (const [project, projectTasks] of groupByProject(tasks)) {
        container.append(element('div', {class: 'group', style: projectHueStyle(project)},
            element('h2', {class: 'group-head'}, project, element('span', {class: 'count'}, `${projectTasks.length}`)),
            element('div', {class: 'rows'}, projectTasks.map(task =>
                element('article', {class: `row-card${humanTaskClass(task)}`, style: repoColorStyle(task.repo), onclick: () => openDialog(task)},
                    element('div', {},
                        element('div', {class: 'title'}, codeLabel(task), titleCase(task.title)),
                        tagList(task),
                        prLink(task),
                        metaFor ? element('div', {class: 'meta'}, metaFor(task)) : null,
                    ),
                    element('div', {class: 'actions', onclick: event => event.stopPropagation()}, actionsFor(task)),
                ),
            )),
        ))
    }
}

function renderBacklog() {
    const tasks = tasksWith('backlog').sort(byOrder)
    renderList($('#view-backlog'), tasks, {
        emptyText: 'The backlog is empty. Add a task with "+ New task".',
        actionsFor: task => [
            element('button', {
                class: 'button primary small',
                onclick: () => updateTask(task.id, {status: 'todo'}, `"${task.title}" moved to To Do`),
            }, 'To Dashboard →'),
        ],
    })
}

function renderArchive() {
    const tasks = tasksWith('archived').sort((a, b) => (b.doneAt || '').localeCompare(a.doneAt || ''))
    renderList($('#view-archive'), tasks, {
        emptyText: 'Nothing archived yet. Tasks land here 7 days after they reach Done.',
        metaFor: task => `Done ${formatDate(task.doneAt)}`,
        actionsFor: task => [
            element('button', {
                class: 'button ghost small',
                onclick: () => updateTask(task.id, {status: 'backlog'}, `"${task.title}" reopened in the backlog`),
            }, 'Reopen'),
        ],
    })
}

function renderCanceled() {
    const tasks = tasksWith('canceled').sort((a, b) => (b.canceledAt || '').localeCompare(a.canceledAt || ''))
    renderList($('#view-canceled'), tasks, {
        emptyText: 'No task was canceled. A task is canceled when it is no longer needed.',
        metaFor: task => `Canceled ${formatDate(task.canceledAt)}`,
        actionsFor: task => [
            element('button', {
                class: 'button ghost small',
                onclick: () => updateTask(task.id, {status: 'backlog'}, `"${task.title}" reopened in the backlog`),
            }, 'Reopen'),
        ],
    })
}

let draggedId = null

function renderDashboard() {
    const container = $('#view-dashboard')
    container.replaceChildren()
    for (const column of COLUMNS) {
        const tasks = state.board.tasks.filter(task => columnOf(task) === column.status && matchesFilters(task)).sort(byOrder)
        const cards = element('div', {class: 'cards'}, tasks.length ? tasks.map(card) : emptyMessage('No tasks'))
        const columnNode = element('section', {class: 'column', 'data-status': column.status},
            element('div', {class: 'column-head'}, column.title, element('span', {class: 'count'}, `${tasks.length}`)),
            cards,
        )
        columnNode.addEventListener('dragover', event => {
            event.preventDefault()
            columnNode.classList.add('drop-target')
            markDropPosition(cards, event.clientY)
        })
        columnNode.addEventListener('dragleave', event => {
            if (!columnNode.contains(event.relatedTarget)) {
                columnNode.classList.remove('drop-target')
                clearDropMarks()
            }
        })
        columnNode.addEventListener('drop', event => {
            event.preventDefault()
            columnNode.classList.remove('drop-target')
            const before = cards.querySelector('.drop-before')
            clearDropMarks()
            if (draggedId) dropTask(draggedId, column.status, tasks, before?.dataset.id)
        })
        container.append(columnNode)
    }
}

function cardFoot(task) {
    const inDone = columnOf(task) === 'done'
    const days = `${daysInDone(task)} day${daysInDone(task) === 1 ? '' : 's'}`
    const daysTitle = task.status === 'canceled' ? `Leaves the Dashboard in ${days} and stays in Canceled` : `Moves to the Done Archive in ${days}`
    const links = [
        repoTag(task),
        prLink(task),
        task.status === 'todo'
            ? element('button', {
                class: 'link-button',
                onclick: event => {
                    event.stopPropagation()
                    updateTask(task.id, {status: 'backlog'}, `"${task.title}" returned to the backlog`)
                },
            }, '← Backlog')
            : null,
    ].filter(Boolean)
    if (!inDone && !links.length) return null
    return element('div', {class: 'card-foot'},
        inDone ? element('span', {class: 'cardFootDays', title: daysTitle}, days) : null,
        links.length ? element('div', {class: 'foot-links'}, links) : null,
    )
}

function card(task) {
    const waitsForHuman = task.status === 'review' && task.reviewedBy === 'human' && task.doneBy !== 'human'
    const node = element('article', {
        class: `card${waitsForHuman ? ' cardHumanReview' : ''}${task.status === 'canceled' ? ' cardCanceled' : ''}${humanTaskClass(task)}`,
        style: repoColorStyle(task.repo),
        draggable: 'true',
        'data-id': task.id,
        onclick: () => openDialog(task),
    },
        task.project || SIZES[task.size] || REVIEWERS[task.reviewedBy]
            ? element('div', {class: 'card-head'},
                task.project ? element('div', {class: 'project-label', style: projectHueStyle(task.project)}, task.project) : null,
                sizeTag(task),
                reviewerTag(task),
            )
            : null,
        element('div', {class: 'title'}, codeLabel(task), titleCase(task.title)),
        cardBlockers(task),
        tagList(task, {onCard: true}),
        cardFoot(task),
    )
    node.addEventListener('dragstart', event => {
        draggedId = task.id
        node.classList.add('dragging')
        event.dataTransfer.effectAllowed = 'move'
        event.dataTransfer.setData('text/plain', task.id)
    })
    node.addEventListener('dragend', () => {
        draggedId = null
        node.classList.remove('dragging')
        clearDropMarks()
    })
    return node
}

function markDropPosition(cards, pointerY) {
    clearDropMarks()
    const target = [...cards.querySelectorAll('.card:not(.dragging)')]
        .find(node => pointerY < node.getBoundingClientRect().top + node.offsetHeight / 2)
    if (target) target.classList.add('drop-before')
}

function clearDropMarks() {
    document.querySelectorAll('.drop-before').forEach(node => node.classList.remove('drop-before'))
}

function dropTask(id, status, columnTasks, beforeId) {
    const task = state.board.tasks.find(item => item.id === id)
    if (!task) return
    const others = columnTasks.filter(item => item.id !== id)
    const index = beforeId ? others.findIndex(item => item.id === beforeId) : others.length
    const previous = others[index - 1]
    const next = others[index]
    let order
    if (previous && next) order = (previous.order + next.order) / 2
    else if (previous) order = previous.order + 1
    else if (next) order = next.order - 1
    else order = 1
    // A move inside a column changes the order only, so a canceled task in Done stays canceled.
    const sameColumn = columnOf(task) === status
    if (sameColumn && task.order === order) return
    const column = COLUMNS.find(item => item.status === status)
    updateTask(id, sameColumn ? {order} : {status, order}, sameColumn ? null : `Moved to ${column.title}`)
}

// ---------- Filters ----------
function fillSelect(select, label, values, current) {
    select.replaceChildren(
        element('option', {value: ''}, label),
        ...sortNames(values).map(value => element('option', {value, selected: value === current}, value)),
    )
}

function renderFilters() {
    const {projects, repos, workTypes} = state.board
    fillSelect($('#filter-project'), 'All projects', projects, filters.project)
    fillSelect($('#filter-repo'), 'All repos', repos, filters.repo)
    fillSelect($('#filter-type'), 'All work types', workTypes, filters.type)
    $('#filter-size').value = filters.size
    $('#clear-filters').hidden = !Object.values(filters).some(Boolean)
    $('#project-options').replaceChildren(...sortNames(projects).map(value => element('option', {value})))
    $('#repo-options').replaceChildren(...sortNames(repos).map(value => element('option', {value})))
}

// ---------- Render ----------
function render() {
    const view = VIEWS[state.view] ? state.view : DEFAULT_VIEW
    $('#view-eyebrow').textContent = VIEWS[view].eyebrow
    $('#view-title').textContent = VIEWS[view].title
    document.querySelectorAll('.views a').forEach(link => link.classList.toggle('active', link.dataset.view === view))
    for (const name of Object.keys(VIEWS)) $(`#view-${name}`).hidden = name !== view
    const onMetrics = view === 'metrics'
    if (!onMetrics) state.lastBoardView = view
    $('.filters').hidden = onMetrics
    $('#new-task').classList.toggle('newTaskHidden', onMetrics)
    $('#new-task').tabIndex = onMetrics ? -1 : 0
    $('#new-task').setAttribute('aria-hidden', String(onMetrics))
    updateSidebar(view)
    if (onMetrics) MetricsPage.show($('#view-metrics'))
    else MetricsPage.hide()
    renderFilters()
    if (view === 'backlog') renderBacklog()
    if (view === 'dashboard') renderDashboard()
    if (view === 'archive') renderArchive()
    if (view === 'canceled') renderCanceled()
}

// ---------- Sidebar ----------
const sidebar = $('#sidebar')
const sidebarToggle = $('#sidebar-toggle')
const sidebarBackdrop = $('#sidebar-backdrop')

function updateSidebar(view) {
    const onBoard = view !== 'metrics'
    const boardLink = $('#sidebar-board')
    boardLink.setAttribute('href', `#${state.lastBoardView}`)
    boardLink.classList.toggle('sidebarLinkActive', onBoard)
    $('#sidebar-metrics').classList.toggle('sidebarLinkActive', !onBoard)
    for (const link of sidebar.querySelectorAll('a[data-view]')) {
        const active = link.dataset.view === view
        link.classList.toggle(link.id ? 'sidebarLinkActive' : 'sidebarSubLinkActive', active)
        if (active) link.setAttribute('aria-current', 'page')
        else link.removeAttribute('aria-current')
    }
}

const sidebarOpen = () => !sidebar.hidden

function setSidebar(open, {restoreFocus = true} = {}) {
    if (open === sidebarOpen()) return
    sidebar.hidden = !open
    sidebarBackdrop.hidden = !open
    sidebarToggle.setAttribute('aria-expanded', String(open))
    if (open) $('#sidebar-board').focus()
    else if (restoreFocus) sidebarToggle.focus()
}

sidebarToggle.addEventListener('click', () => setSidebar(!sidebarOpen()))
sidebarBackdrop.addEventListener('click', () => setSidebar(false))
sidebar.addEventListener('click', event => {
    if (event.target.closest('a')) setSidebar(false)
})
document.addEventListener('keydown', event => {
    if (!sidebarOpen()) return
    if (event.key === 'Escape') {
        event.preventDefault()
        setSidebar(false)
    } else if (event.key === 'Tab') {
        const stops = [sidebarToggle, ...sidebar.querySelectorAll('a')]
        const index = stops.indexOf(document.activeElement)
        const next = event.shiftKey ? (index <= 0 ? stops.length - 1 : index - 1) : (index === stops.length - 1 ? 0 : index + 1)
        event.preventDefault()
        stops[next].focus()
    }
})

// ---------- Dialog ----------
const dialog = $('#task-dialog')
const form = $('#task-form')
let selectedTypes = new Set()

function renderTypePicker() {
    const types = sortNames(new Set([...(state.editable ? state.board.workTypes : []), ...selectedTypes]))
    $('#type-picker').replaceChildren(...types.map(type =>
        element('button', {
            type: 'button',
            disabled: !state.editable,
            class: `chip${selectedTypes.has(type) ? ' on' : ''}`,
            style: hueStyle(type),
            'aria-pressed': String(selectedTypes.has(type)),
            onclick: () => {
                if (selectedTypes.has(type)) selectedTypes.delete(type)
                else selectedTypes.add(type)
                renderTypePicker()
            },
        }, type),
    ))
}

// Success criteria lines such as "- [ ] text" are the checklist. A tick changes the text of its line.
const CHECKLIST_LINE = /^(\s*[-*] \[)([ xX])(\] )(.*)$/

function renderChecklist() {
    const container = $('#criteria-checklist')
    const criteria = form.elements.successCriteria
    const lines = criteria.value.split('\n')
    const items = lines.map((line, index) => ({index, match: line.match(CHECKLIST_LINE)})).filter(item => item.match)
    container.hidden = !items.length
    // The read-only view shows the checklist alone, unless the text has more than checklist items.
    criteria.hidden = !state.editable && items.length > 0 && items.length === lines.filter(line => line.trim()).length
    container.replaceChildren(...items.map(({index, match}) => {
        const box = element('input', {
            type: 'checkbox',
            class: 'criteria-checklist-box',
            'aria-disabled': !state.editable,
            // Not "disabled": the browser would draw the ticks in pale grey.
            onclick: event => {
                if (!state.editable) event.preventDefault()
            },
            onchange: event => {
                lines[index] = `${match[1]}${event.target.checked ? 'x' : ' '}${match[3]}${match[4]}`
                criteria.value = lines.join('\n')
            },
        })
        box.checked = match[2] !== ' '
        return element('label', {class: 'criteria-checklist-item'}, box, element('span', {}, match[4]))
    }))
}

// Blocked By: the tasks that must be done before this one can start. "Blocks" lists the tasks that wait for this one.
let selectedBlockers = []

// The tasks that depend on this one, directly or not. They can't become its blockers: that would make a loop.
function dependentsOf(id) {
    const found = new Set()
    const stack = [id]
    while (stack.length) {
        const current = stack.pop()
        for (const task of state.board.tasks) {
            if ((task.blockedBy || []).includes(current) && !found.has(task.id)) {
                found.add(task.id)
                stack.push(task.id)
            }
        }
    }
    return found
}

function blockerItem(id, {removable}) {
    const task = state.board.tasks.find(item => item.id === id)
    const finished = task && FINISHED_STATUSES.includes(task.status)
    const name = task ? codedTitle(task) : id
    return element('li', {class: 'taskFormBlockersItem'},
        task && !state.editable
            ? element('button', {type: 'button', class: 'taskFormBlockersLink', onclick: () => openDialog(task)}, name)
            : element('span', {class: 'taskFormBlockersName'}, name),
        element('span', {class: finished ? 'taskFormBlockersStatusDone' : 'taskFormBlockersStatus'},
            task ? STATUS_NAMES[task.status] ?? task.status : 'Not found'),
        removable
            ? element('button', {
                type: 'button',
                class: 'taskFormBlockersRemove',
                'aria-label': `Remove blocker ${name}`,
                title: 'Remove',
                onclick: () => {
                    selectedBlockers = selectedBlockers.filter(item => item !== id)
                    renderBlockers()
                },
            }, element('span', {'aria-hidden': 'true'}, '×'))
            : null,
    )
}

function renderBlockers() {
    const current = state.editing
    $('#blocker-list').replaceChildren(...selectedBlockers.map(id => blockerItem(id, {removable: state.editable})))
    $('#blockers-empty').hidden = state.editable || selectedBlockers.length > 0
    const select = $('#add-blocker')
    select.hidden = !state.editable
    if (state.editable) {
        const excluded = current ? dependentsOf(current.id) : new Set()
        const choices = state.board.tasks.filter(task => task.id !== current?.id && !selectedBlockers.includes(task.id) && !excluded.has(task.id))
        select.replaceChildren(
            element('option', {value: ''}, 'Add a blocker…'),
            ...groupByProject(choices.sort((a, b) => a.title.localeCompare(b.title))).map(([project, tasks]) =>
                element('optgroup', {label: project}, tasks.map(task =>
                    element('option', {value: task.id}, `${codedTitle(task)} (${STATUS_NAMES[task.status] ?? task.status})`)))),
        )
    }
    const blocks = current ? state.board.tasks.filter(task => (task.blockedBy || []).includes(current.id)) : []
    $('#blocks-field').hidden = !blocks.length
    $('#blocks-list').replaceChildren(...blocks.map(task => blockerItem(task.id, {removable: false})))
}

$('#add-blocker').addEventListener('change', event => {
    const id = event.target.value
    if (id && !selectedBlockers.includes(id)) selectedBlockers.push(id)
    renderBlockers()
})

// The last change to the blockers, from the task's history (data/dependency-history.jsonl).
async function showBlockerHistory(task) {
    const line = $('#blockers-history')
    line.hidden = true
    if (!task) return
    try {
        const history = await api('GET', `tasks/${encodeURIComponent(task.id)}/history`)
        if (state.editing?.id !== task.id || !history.dependencies.length) return
        const last = history.dependencies[history.dependencies.length - 1]
        const count = history.dependencies.length
        line.textContent = `Blockers last changed ${formatDate(last.at)} (${count} change${count === 1 ? '' : 's'})`
        line.hidden = false
    } catch {
        // The history is extra information: the dialog works without it.
    }
}

// A new size brings its own reviewer, unless the reviewer was changed from the old size's default.
let dialogSize = ''
function syncReviewer() {
    const size = form.elements.size.value
    const reviewer = form.elements.reviewedBy.value
    const isDefault = reviewer === (state.board.settings.reviewerBySize[dialogSize] ?? 'robot')
    if (size && (!reviewer || isDefault)) form.elements.reviewedBy.value = state.board.settings.reviewerBySize[size]
    dialogSize = size
}

const TEXT_FIELDS = [...form.querySelectorAll('input:not([type="radio"]), textarea')]
for (const field of TEXT_FIELDS) field.dataset.placeholder = field.placeholder

// A task opens read-only. The pencil makes the fields editable, and a new task starts that way.
function setEditable(editable) {
    const task = state.editing
    state.editable = editable
    form.classList.toggle('taskFormReadOnly', !editable)
    $('#dialog-title').textContent = editable ? (task ? 'Edit Task' : 'New Task') : codedTitle(task)
    for (const field of TEXT_FIELDS) {
        field.readOnly = !editable
        field.placeholder = editable ? field.dataset.placeholder : '—'
    }
    for (const field of [form.elements.status, ...form.elements.size, ...form.elements.reviewedBy, ...form.elements.doneBy]) field.disabled = !editable
    $('#edit-task').hidden = editable
    $('#cancel-task').hidden = editable || FINISHED_STATUSES.includes(task.status)
    for (const id of ['#task-title-field', '#add-type-row', '#dialog-foot']) $(id).hidden = !editable
    const link = editable ? null : prLink(task)
    form.elements.prLink.hidden = Boolean(link)
    $('#task-pr-link').replaceChildren(...(link ? [link] : []))
    renderTypePicker()
    renderChecklist()
    renderBlockers()
}

function openDialog(task = null) {
    state.editing = task
    form.reset()
    $('#delete-task').hidden = !task
    const defaults = {
        status: state.view === 'dashboard' ? 'todo' : 'backlog',
        project: filters.project,
        repo: filters.repo,
        size: SIZES[filters.size] ? filters.size : '',
        doneBy: 'agent',
    }
    for (const field of ['title', 'project', 'repo', 'size', 'reviewedBy', 'doneBy', 'description', 'successCriteria', 'tests', 'prLink', 'status']) {
        form.elements[field].value = task ? (task[field] ?? '') : (defaults[field] ?? '')
    }
    dialogSize = form.elements.size.value
    if (!task) syncReviewer()
    $('#task-link').hidden = !task
    $('#task-link-url').textContent = task ? taskLink(task.id) : ''
    if (task) history.replaceState(null, '', `#task/${task.id}`)
    selectedTypes = new Set(task ? task.workTypes : (filters.type ? [filters.type] : []))
    selectedBlockers = task ? [...(task.blockedBy || [])] : []
    setEditable(!task)
    showBlockerHistory(task)
    openedForm = formSnapshot()
    if (!dialog.open) dialog.showModal()
    dialog.scrollTop = 0
    if (task) $('#dialog-title').focus()
    else form.elements.title.focus()
}

function readForm() {
    return {
        title: form.elements.title.value,
        project: form.elements.project.value,
        repo: form.elements.repo.value,
        size: form.elements.size.value,
        reviewedBy: form.elements.reviewedBy.value,
        doneBy: form.elements.doneBy.value,
        description: form.elements.description.value,
        successCriteria: form.elements.successCriteria.value,
        tests: form.elements.tests.value,
        prLink: form.elements.prLink.value,
        status: form.elements.status.value,
        workTypes: [...selectedTypes],
        blockedBy: [...selectedBlockers],
    }
}

let openedForm = ''
const formSnapshot = () => JSON.stringify({...readForm(), workTypes: [...selectedTypes].sort()})

// A click on the background closes the dialog. The press must start there too, so that
// selecting text with the mouse and letting go outside the dialog doesn't close it.
function isBackground(event) {
    const box = dialog.getBoundingClientRect()
    return event.target === dialog && (event.clientX < box.left || event.clientX > box.right
        || event.clientY < box.top || event.clientY > box.bottom)
}

let pressedBackground = false
dialog.addEventListener('pointerdown', event => {
    pressedBackground = isBackground(event)
})
dialog.addEventListener('click', event => {
    if (!pressedBackground || !isBackground(event)) return
    if (state.editable && formSnapshot() !== openedForm && !confirm('Close without saving your changes?')) return
    dialog.close()
})
$('#edit-task').addEventListener('click', () => {
    setEditable(true)
    form.elements.title.focus()
})

// A task link (#task/<id>) shows the view the task is in and opens it.
const OWN_VIEWS = {backlog: 'backlog', archived: 'archive', canceled: 'canceled'}
const viewFor = task => COLUMNS.some(column => column.status === columnOf(task)) ? 'dashboard' : OWN_VIEWS[task.status]

function openLinkedTask() {
    const id = state.linkedTaskId
    if (!id || !state.loaded) return
    state.linkedTaskId = null
    const task = state.board.tasks.find(item => item.id === id)
    if (!task) {
        history.replaceState(null, '', `#${state.view}`)
        toast(`Task ${id} was not found`)
        return
    }
    state.view = viewFor(task)
    render()
    openDialog(task)
}

dialog.addEventListener('close', () => {
    if (location.hash.startsWith('#task/')) history.replaceState(null, '', `#${state.view}`)
})

$('#copy-task-link').addEventListener('click', async () => {
    const url = $('#task-link-url').textContent
    try {
        await navigator.clipboard.writeText(url)
        toast('Task link copied')
    } catch {
        toast(url)
    }
})

function addWorkType() {
    const input = $('#new-type')
    const name = input.value.trim()
    if (!name) return
    selectedTypes.add(name)
    input.value = ''
    renderTypePicker()
}

// Only the changed fields are saved, so a tick or a reviewer that an agent set while the dialog was open stays.
// A new size takes the reviewer shown in the dialog with it, or the server would set the size's default.
function changedFields(task, payload) {
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)
    const changed = Object.entries(payload).filter(([field, value]) => field === 'workTypes'
        ? !same([...value].sort(), [...(task.workTypes ?? [])].sort())
        : field === 'blockedBy'
            ? !same(value, task.blockedBy ?? [])
            : value !== (task[field] ?? ''))
    const result = Object.fromEntries(changed)
    if ('size' in result) result.reviewedBy = payload.reviewedBy
    return result
}

form.addEventListener('submit', async event => {
    event.preventDefault()
    if (!state.editable) return
    const payload = readForm()
    try {
        if (state.editing) {
            await api('PATCH', `tasks/${encodeURIComponent(state.editing.id)}`, changedFields(state.editing, payload))
            toast('Task saved')
        } else {
            await api('POST', 'tasks', payload)
            toast('Task created')
        }
        dialog.close()
        await loadBoard()
    } catch (error) {
        toast(error.message)
    }
})

$('#delete-task').addEventListener('click', async () => {
    const task = state.editing
    if (!task || !confirm(`Delete "${task.title}"? This cannot be undone.`)) return
    try {
        await api('DELETE', `tasks/${encodeURIComponent(task.id)}`)
        dialog.close()
        toast('Task deleted')
        await loadBoard()
    } catch (error) {
        toast(error.message)
    }
})

// Its own dialog, because the "Cancel" button of confirm() would mean "keep the task" here.
const cancelDialog = $('#cancel-dialog')
$('#cancel-task').addEventListener('click', () => {
    $('#cancel-dialog-text').textContent = `"${codedTitle(state.editing)}" moves to Done and is marked as canceled. The metrics count it as canceled, not under its size.`
    cancelDialog.returnValue = ''
    cancelDialog.showModal()
})
cancelDialog.addEventListener('close', async () => {
    if (cancelDialog.returnValue !== 'cancel') return
    try {
        await api('PATCH', `tasks/${encodeURIComponent(state.editing.id)}`, {status: 'canceled'})
        dialog.close()
        toast('Task canceled')
        await loadBoard()
    } catch (error) {
        toast(error.message)
    }
})

form.elements.successCriteria.addEventListener('input', renderChecklist)
for (const radio of form.elements.size) radio.addEventListener('change', syncReviewer)
$('#add-type').addEventListener('click', addWorkType)
$('#new-type').addEventListener('keydown', event => {
    if (event.key === 'Enter') {
        event.preventDefault()
        addWorkType()
    }
})
document.querySelectorAll('[data-close]').forEach(button => button.addEventListener('click', () => dialog.close()))
$('#new-task').addEventListener('click', () => openDialog())

// ---------- Toast ----------
let toastTimer
function toast(message) {
    const node = $('#toast')
    node.textContent = message
    node.classList.add('show')
    clearTimeout(toastTimer)
    toastTimer = setTimeout(() => node.classList.remove('show'), 2600)
}

// ---------- Filters and routing ----------
$('#filter-text').addEventListener('input', event => {
    filters.text = event.target.value.trim()
    render()
})
for (const [key, id] of [['project', '#filter-project'], ['repo', '#filter-repo'], ['type', '#filter-type'], ['size', '#filter-size']]) {
    $(id).addEventListener('change', event => {
        filters[key] = event.target.value
        render()
    })
}
$('#clear-filters').addEventListener('click', () => {
    Object.assign(filters, EMPTY_FILTERS)
    $('#filter-text').value = ''
    render()
})

function syncView() {
    const hash = location.hash.replace('#', '')
    if (hash.startsWith('task/')) {
        state.linkedTaskId = decodeURIComponent(hash.slice(5))
        openLinkedTask()
        return
    }
    state.view = hash || DEFAULT_VIEW
    render()
}

window.addEventListener('hashchange', syncView)
window.addEventListener('focus', loadBoard)
syncView()
loadBoard()
