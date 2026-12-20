'use strict'

// Metrics page. app.js calls MetricsPage.show(container) when #metrics opens and MetricsPage.hide() on every other view.
const MetricsPage = (() => {
    const REFRESH_MS = 5 * 60 * 1000
    const SAFE_URL = /^https?:\/\//i
    // These rows hold facts that the chart can't show.
    const ROWS_ALWAYS_SHOWN = new Set(['measurement-health', 'policy-compliance'])
    const page = {container: null, open: false, timer: null, request: 0, controller: null, loading: false,
        payload: null, loadedAt: 0, failure: null, built: false, openData: new Set()}
    const parts = {}

    const node = (tag, className, text) => {
        const created = document.createElement(tag)
        if (className) created.className = className
        if (text !== undefined && text !== null) created.textContent = text
        return created
    }

    const formatTime = iso => {
        const date = new Date(iso)
        if (!iso || Number.isNaN(date.getTime())) return ''
        return date.toLocaleString(undefined, {month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'})
    }

    function build() {
        parts.status = node('p', 'metricsHeaderStatus')
        parts.status.setAttribute('role', 'status')
        parts.refresh = node('button', 'button ghost small metricsHeaderRefresh', 'Refresh')
        parts.refresh.type = 'button'
        parts.refresh.addEventListener('click', () => load(true))
        parts.notice = node('p', 'metricsNotice')
        parts.notice.setAttribute('role', 'status')
        parts.body = node('div', 'metricsBody')
        const header = node('div', 'metricsHeader', null)
        header.append(parts.status, parts.refresh)
        page.container.replaceChildren(header, parts.notice, parts.body)
        page.built = true
    }

    function renderHeader() {
        const payload = page.payload
        const bits = []
        if (page.loading) bits.push(payload ? 'Refreshing…' : 'Loading…')
        if (payload) {
            bits.push(`Updated ${formatTime(payload.generatedAt)}`)
            if (payload.githubAt) bits.push(`GitHub data from ${formatTime(payload.githubAt)}`)
        }
        parts.status.textContent = bits.join(' · ')
        parts.refresh.disabled = page.loading
        const notes = []
        if (page.failure) notes.push(`Could not refresh the metrics: ${page.failure}.${payload ? ' Showing the last data.' : ''}`)
        if (payload && payload.stale) notes.push(`The GitHub data is out of date.${payload.error ? ` ${payload.error}` : ''}`)
        else if (payload && payload.error) notes.push(payload.error)
        parts.notice.textContent = notes.join(' ')
        parts.notice.hidden = !notes.length
    }

    function rowNode(row) {
        const item = node('li', 'metricsCardRow')
        item.append(node('span', 'metricsCardRowLabel', row.label))
        const value = row.value === undefined || row.value === null ? '' : String(row.value)
        if (typeof row.href === 'string' && SAFE_URL.test(row.href)) {
            const link = node('a', 'metricsCardRowLink', value || 'Open')
            link.href = row.href
            link.target = '_blank'
            link.rel = 'noopener noreferrer'
            item.append(link)
        } else {
            item.append(node('span', 'metricsCardRowValue', value))
        }
        return item
    }

    function cardNode(metric) {
        const card = node('article', 'metricsCard')
        const head = node('header', 'metricsCardHead')
        head.append(node('span', 'metricsCardNumber', String(metric.number)), node('h3', 'metricsCardTitle', metric.title))
        if (metric.status === 'partial') head.append(node('span', 'metricsCardTag', 'Partial'))
        card.append(head)

        if (metric.status === 'no_data') {
            card.append(node('p', 'metricsCardValue metricsCardValueEmpty', 'No data yet'))
            if (metric.needs) card.append(node('p', 'metricsCardNeeds', metric.needs))
        } else {
            card.append(node('p', 'metricsCardValue', metric.value === null || metric.value === undefined ? '' : String(metric.value)))
            if (metric.detail) card.append(node('p', 'metricsCardDetail', metric.detail))
            if (metric.status === 'partial' && metric.needs) card.append(node('p', 'metricsCardNeeds', metric.needs))
        }
        if (metric.chart) card.append(MetricsChart.draw(metric.chart, metric))
        const rows = Array.isArray(metric.rows) ? metric.rows.slice(0, 8) : []
        const rowsShown = ROWS_ALWAYS_SHOWN.has(metric.id) || !metric.chart
        const list = node('ul', 'metricsCardRows')
        for (const row of rows) list.append(rowNode(row))
        if (rows.length && rowsShown) card.append(list)
        const marks = metric.chart ? MetricsChart.table(metric.chart) : null
        if (marks || (rows.length && !rowsShown)) {
            const data = node('details', 'metricsCardData')
            data.open = page.openData.has(metric.id)
            data.addEventListener('toggle', () => page.openData[data.open ? 'add' : 'delete'](metric.id))
            data.append(node('summary', 'metricsCardDataSummary', 'Show data'))
            if (rows.length && !rowsShown) data.append(list)
            if (marks) data.append(marks)
            card.append(data)
        }
        if (metric.measures) {
            const measures = node('p', 'metricsCardText')
            measures.append(node('strong', 'metricsCardTextLabel', 'Measures: '), document.createTextNode(metric.measures))
            card.append(measures)
        }
        if (metric.useful) {
            const useful = node('p', 'metricsCardText')
            useful.append(node('strong', 'metricsCardTextLabel', 'Why it helps: '), document.createTextNode(metric.useful))
            card.append(useful)
        }
        return card
    }

    function renderBody() {
        const payload = page.payload
        if (!payload) {
            parts.body.replaceChildren(node('p', 'metricsEmpty', page.failure ? 'No metrics to show.' : 'Loading metrics…'))
            return
        }
        const groups = new Map()
        for (const metric of payload.metrics || []) {
            const key = metric.group || 'Other'
            if (!groups.has(key)) groups.set(key, [])
            groups.get(key).push(metric)
        }
        const sections = []
        for (const [name, metrics] of groups) {
            const section = node('section', 'metricsGroup')
            section.append(node('h2', 'metricsGroupTitle', name))
            const grid = node('div', 'metricsGroupGrid')
            for (const metric of metrics) grid.append(cardNode(metric))
            section.append(grid)
            sections.push(section)
        }
        parts.body.replaceChildren(...sections)
    }

    async function load(force = false) {
        if (!page.open) return
        if (page.controller) page.controller.abort()
        const request = ++page.request
        const controller = new AbortController()
        page.controller = controller
        page.loading = true
        renderHeader()
        if (!page.payload) renderBody()
        try {
            const response = await fetch(`/api/metrics${force ? '?force=1' : ''}`, {signal: controller.signal})
            const data = await response.json().catch(() => ({}))
            if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`)
            if (request !== page.request || !page.open) return
            page.payload = data
            page.failure = null
            page.loadedAt = Date.now()
            renderBody()
        } catch (error) {
            if (request !== page.request || !page.open || error.name === 'AbortError') return
            page.failure = error.message || 'Unknown error'
            if (!page.payload) renderBody()
        }
        if (request === page.request) {
            page.loading = false
            page.controller = null
            renderHeader()
        }
    }

    function tick() {
        if (document.visibilityState === 'visible') load(false)
    }

    document.addEventListener('visibilitychange', () => {
        if (page.open && document.visibilityState === 'visible' && Date.now() - page.loadedAt >= REFRESH_MS) load(false)
    })

    return {
        show(container) {
            if (page.open && page.container === container) return
            page.container = container
            page.open = true
            if (!page.built) build()
            else if (!container.contains(parts.body)) container.replaceChildren(parts.status.parentNode, parts.notice, parts.body)
            renderHeader()
            renderBody()
            load(false)
            page.timer = setInterval(tick, REFRESH_MS)
        },
        hide() {
            if (!page.open) return
            page.open = false
            clearInterval(page.timer)
            page.timer = null
            page.request += 1
            if (page.controller) page.controller.abort()
            page.controller = null
            page.loading = false
        },
    }
})()
