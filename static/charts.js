'use strict'

// Charts for the Metrics page, drawn as HTML from the `chart` part of a metric (see metrics.py).
const MetricsChart = (() => {
    const SAFE_URL = /^https?:\/\//i
    const MINUTE = 60
    const HOUR = 3600
    const DAY = 86400
    const TIME_STEPS = [MINUTE, 5 * MINUTE, 15 * MINUTE, HOUR, 3 * HOUR, 6 * HOUR, 12 * HOUR, DAY, 2 * DAY, 5 * DAY, 10 * DAY, 30 * DAY]
    const TIME_LOG_TICKS = [1, 10, MINUTE, 10 * MINUTE, HOUR, 6 * HOUR, DAY, 7 * DAY, 30 * DAY, 365 * DAY]
    const LOG_RANGE = 30
    const MAX_STEPS = 5
    const DOT_LANES = [0, -7, 7]
    const tooltip = {box: null}

    const node = (tag, className, text) => {
        const created = document.createElement(tag)
        if (className) created.className = className
        if (text !== undefined && text !== null) created.textContent = text
        return created
    }

    const trim = number => String(Number(number.toFixed(1)))

    function format(value, unit) {
        if (unit === 'seconds') {
            if (value < MINUTE) return `${Math.round(value)} s`
            if (value < HOUR) return `${Math.round(value / MINUTE)} min`
            if (value < 2 * DAY && value !== DAY) return `${trim(value / HOUR)} h`
            return `${trim(value / DAY)} d`
        }
        if (unit === 'tokens' && value >= 1e6) return `${trim(value / 1e6)}M`
        if (unit === 'tokens' && value >= 1000) return `${trim(value / 1000)}k`
        return trim(value)
    }

    const formatDate = time => new Date(time).toLocaleDateString(undefined, {month: 'short', day: 'numeric'})

    function linearScale(top, unit) {
        let step
        if (unit === 'seconds') {
            step = TIME_STEPS.find(size => top / size <= MAX_STEPS) || Math.ceil(top / DAY / MAX_STEPS) * DAY
        } else {
            const power = 10 ** Math.floor(Math.log10(top / MAX_STEPS))
            step = [1, 2, 5, 10].map(size => size * power).find(size => top / size <= MAX_STEPS)
            if (unit === 'count') step = Math.max(1, Math.ceil(step))
        }
        const steps = Math.ceil(top / step)
        return {
            at: value => 100 * value / (steps * step),
            ticks: Array.from({length: steps + 1}, (_, index) => index * step),
            log: false,
        }
    }

    function logScale(low, high, unit) {
        const all = unit === 'seconds' ? TIME_LOG_TICKS : Array.from({length: 12}, (_, power) => 10 ** power)
        const first = Math.max(0, all.findLastIndex(tick => tick <= low))
        const found = all.findIndex(tick => tick >= high)
        const ticks = all.slice(first, (found < 0 ? all.length - 1 : found) + 1)
        const start = Math.log(ticks[0])
        const width = Math.log(ticks[ticks.length - 1]) - start
        return {
            at: value => Math.min(100, 100 * (Math.log(Math.max(value, ticks[0])) - start) / width),
            ticks,
            log: true,
        }
    }

    function dateScale(times, until) {
        const start = Math.min(...times)
        const width = Math.max(until - start, DAY * 1000)
        return {at: time => 100 * (time - start) / width, ticks: [0, 1, 2, 3].map(index => start + width * index / 3), log: false}
    }

    function showTip(mark, value, label) {
        if (!tooltip.box) {
            tooltip.box = node('div', 'metricsTip')
            tooltip.box.append(node('strong', 'metricsTipValue'), node('span', 'metricsTipLabel'))
            document.body.append(tooltip.box)
        }
        const box = tooltip.box
        box.firstChild.textContent = value
        box.lastChild.textContent = label
        box.hidden = false
        const place = mark.getBoundingClientRect()
        const left = Math.min(window.innerWidth - box.offsetWidth - 8, Math.max(8, place.left + place.width / 2 - box.offsetWidth / 2))
        const above = place.top - box.offsetHeight - 8
        box.style.left = `${left}px`
        box.style.top = `${above > 8 ? above : place.bottom + 8}px`
    }

    function hideTip() {
        if (tooltip.box) tooltip.box.hidden = true
    }

    window.addEventListener('scroll', hideTip, {passive: true})
    window.addEventListener('hashchange', hideTip)

    function markNode(className, href, value, label) {
        const linked = typeof href === 'string' && SAFE_URL.test(href)
        const mark = node(linked ? 'a' : 'span', className)
        if (linked) {
            mark.href = href
            mark.target = '_blank'
            mark.rel = 'noopener noreferrer'
            mark.setAttribute('aria-label', `${label}: ${value}`)
        }
        mark.addEventListener('pointerenter', () => showTip(mark, value, label))
        mark.addEventListener('pointerleave', hideTip)
        mark.addEventListener('focus', () => showTip(mark, value, label))
        mark.addEventListener('blur', hideTip)
        return mark
    }

    const seriesAt = (chart, index) => (chart.series || [])[index] || {label: '', tone: 'main'}
    // Too few items: the main colour turns grey, so the chart doesn't look conclusive.
    const toneClass = (chart, tone) => `metricsTone-${chart.few && tone === 'main' ? 'few' : tone}`
    const totalOf = row => (row.parts || []).reduce((sum, part) => sum + part.value, 0)

    function dotNode(chart, {left, tone, href, value, label, lane = 0}) {
        const mark = markNode('metricsDot', href, value, label)
        mark.style.left = `${left}%`
        mark.style.top = `calc(50% + ${lane}px)`
        mark.append(node('span', `metricsDotMark metricsDotMark-${tone} ${toneClass(chart, tone)}`))
        return mark
    }

    function scaleFor(chart) {
        const points = chart.rows.flatMap(row => row.points || [])
        if (chart.type === 'timeline') {
            return points.length ? dateScale(points.map(point => Date.parse(point.at)), Date.parse(chart.until)) : null
        }
        let values = points.map(point => point.value)
        if (chart.type === 'bars') values = chart.rows.filter(row => row.parts).map(totalOf)
        if (chart.type === 'dumbbell') values = chart.rows.flatMap(row => [row.before, row.after]).filter(Number.isFinite)
        if (!values.length) return null
        if (chart.share) return {at: value => value, ticks: [0, 25, 50, 75, 100], log: false}
        if (chart.line) values.push(chart.line.value)
        const high = Math.max(...values)
        if (!high) return linearScale(1, chart.unit)
        const low = Math.min(...values.filter(value => value > 0))
        return chart.type === 'dots' && high / low > LOG_RANGE ? logScale(low, high, chart.unit) : linearScale(high, chart.unit)
    }

    function fillBars(chart, row, scale, track) {
        const bar = node('span', 'metricsBar')
        bar.style.width = `${chart.share ? 100 : scale.at(totalOf(row))}%`
        for (const part of row.parts || []) {
            if (!part.value) continue
            const name = [row.label, seriesAt(chart, part.series).label, part.tip].filter(Boolean).join(', ')
            const tone = toneClass(chart, seriesAt(chart, part.series).tone)
            const mark = markNode(`metricsBarPart ${tone}`, row.href, format(part.value, chart.unit), name)
            mark.style.flexGrow = part.value
            bar.append(mark)
        }
        track.append(bar)
    }

    function fillDots(chart, row, scale, track) {
        if (Number.isFinite(row.median)) {
            const tick = markNode('metricsMedian', null, format(row.median, chart.unit), `${row.label}: median`)
            tick.style.left = `${scale.at(row.median)}%`
            track.append(tick)
        }
        const sorted = [...(row.points || [])].sort((first, second) => first.value - second.value)
        sorted.forEach((point, index) => track.append(dotNode(chart, {
            left: scale.at(point.value),
            tone: 'main',
            href: point.href,
            value: format(point.value, chart.unit),
            label: point.tip || row.label,
            lane: sorted.length > 2 ? DOT_LANES[index % DOT_LANES.length] : 0,
        })))
    }

    function fillTimeline(chart, row, scale, track) {
        // Vertical offsets keep same-day runs apart. Later series (failures) go on top.
        const lanes = new Map([...(row.points || [])].sort((first, second) => Date.parse(first.at) - Date.parse(second.at))
            .map((point, index) => [point, DOT_LANES[index % DOT_LANES.length]]))
        const ordered = [...lanes.keys()].sort((first, second) => first.series - second.series)
        for (const point of ordered) {
            track.append(dotNode(chart, {
                left: scale.at(Date.parse(point.at)),
                tone: seriesAt(chart, point.series).tone,
                href: point.href,
                value: formatDate(point.at),
                label: point.tip,
                lane: lanes.get(point),
            }))
        }
    }

    function fillDumbbell(chart, row, scale, track) {
        const ends = [row.before, row.after]
        if (ends.every(Number.isFinite)) {
            const link = node('span', 'metricsDumbbellLink')
            link.style.left = `${scale.at(Math.min(...ends))}%`
            link.style.width = `${scale.at(Math.max(...ends)) - scale.at(Math.min(...ends))}%`
            track.append(link)
        }
        ends.forEach((value, index) => {
            if (!Number.isFinite(value)) return
            const {label, tone} = seriesAt(chart, index)
            track.append(dotNode(chart, {left: scale.at(value), tone, value: format(value, chart.unit), label: `${row.label}: ${label}`}))
        })
    }

    const FILL = {bars: fillBars, dots: fillDots, timeline: fillTimeline, dumbbell: fillDumbbell}

    function noteFor(chart, row) {
        if (row.note) return row.note
        if (chart.type === 'bars' && row.parts) return format(totalOf(row), chart.unit)
        if (chart.type === 'timeline' && row.points) {
            return `${row.points.filter(point => point.series === 1).length} of ${row.points.length} failed`
        }
        return ''
    }

    function legendNode(chart) {
        const entries = chart.series || []
        const hasMedian = chart.rows.some(row => Number.isFinite(row.median))
        if (entries.length < 2 && !hasMedian) return null
        const legend = node('p', 'metricsLegend')
        const add = (className, label) => {
            const item = node('span', 'metricsLegendItem')
            item.append(node('span', className), document.createTextNode(label))
            legend.append(item)
        }
        for (const {label, tone} of entries) {
            const shape = chart.type === 'bars' ? 'metricsLegendSwatch' : `metricsDotMark metricsDotMark-${tone}`
            add(`${shape} ${toneClass(chart, tone)}`, label)
        }
        if (hasMedian) add('metricsLegendMedian', 'Median')
        return legend
    }

    function tickText(chart, tick) {
        if (chart.share) return `${tick}%`
        return chart.type === 'timeline' ? formatDate(tick) : format(tick, chart.unit)
    }

    function axisNode(chart, scale) {
        const axis = node('div', 'metricsAxis')
        const last = scale.ticks.length - 1
        scale.ticks.forEach((tick, index) => {
            const edge = index === 0 ? ' metricsAxisTickFirst' : index === last ? ' metricsAxisTickLast' : ''
            const label = node('span', `metricsAxisTick${edge}`, tickText(chart, tick))
            label.style.left = `${scale.at(tick)}%`
            axis.append(label)
        })
        return axis
    }

    function lineNode(className, left) {
        const line = node('span', className)
        line.style.left = `${left}%`
        return line
    }

    function draw(chart, metric) {
        const figure = node('figure', 'metricsChart')
        const scale = scaleFor(chart)
        if (chart.question) figure.append(node('figcaption', 'metricsChartQuestion', chart.question))
        const legend = legendNode(chart)
        if (legend) figure.append(legend)
        const plot = node('div', 'metricsPlot')
        for (const row of chart.rows.length ? chart.rows : [{label: ''}]) {
            const track = node('div', `metricsTrack metricsTrack-${chart.type}`)
            if (scale) {
                for (const tick of scale.ticks) track.append(lineNode('metricsGridLine', scale.at(tick)))
                FILL[chart.type](chart, row, scale, track)
                if (chart.line) track.append(lineNode('metricsThreshold', scale.at(chart.line.value)))
            }
            plot.append(node('span', 'metricsPlotLabel', row.label), track, node('span', 'metricsPlotNote', scale ? noteFor(chart, row) : ''))
        }
        plot.append(scale ? axisNode(chart, scale) : node('div', 'metricsAxis'))
        figure.append(plot)
        const notes = []
        if (metric.status === 'no_data') notes.push('Empty graph: it fills when the first data arrives.')
        else if (!scale) notes.push('Nothing to draw now.')
        if (chart.line && scale) notes.push(`The dark line marks ${chart.line.label}.`)
        if (scale && scale.log) notes.push('The scale is logarithmic: each step is several times longer than the one before.')
        if (chart.few) notes.push(`Grey: too few items to compare (n = ${metric.n}).`)
        if (notes.length) figure.append(node('p', 'metricsChartNote', notes.join(' ')))
        return figure
    }

    // Every mark as a table row, so that no value needs the mouse.
    function table(chart) {
        const cells = []
        for (const row of chart.rows) {
            for (const part of row.parts || []) cells.push([row.label, seriesAt(chart, part.series).label || part.tip, format(part.value, chart.unit)])
            for (const point of row.points || []) {
                cells.push(chart.type === 'timeline'
                    ? [row.label, seriesAt(chart, point.series).label, formatDate(point.at)]
                    : [row.label, point.tip, format(point.value, chart.unit)])
            }
            [row.before, row.after].forEach((value, index) => {
                if (Number.isFinite(value)) cells.push([row.label, seriesAt(chart, index).label, format(value, chart.unit)])
            })
        }
        if (!cells.length) return null
        const scroller = node('div', 'metricsDataScroller')
        const grid = node('table', 'metricsDataTable')
        const body = node('tbody')
        for (const values of cells) {
            const line = node('tr')
            values.forEach((value, index) => line.append(node('td', index === 2 ? 'metricsDataValue' : 'metricsDataCell', value)))
            body.append(line)
        }
        grid.append(body)
        scroller.append(grid)
        return scroller
    }

    return {draw, table}
})()
