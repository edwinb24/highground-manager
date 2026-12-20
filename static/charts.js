'use strict'

// Charts for the Metrics page: lines over weeks, columns and a pie. They return DOM nodes and know nothing about the data's meaning.
// Text from the logs goes in with textContent only. `tone` picks the colour: main, second, third, or the size of a task (metrics.css).
const MetricsChart = (() => {
    const SVG = 'http://www.w3.org/2000/svg'
    const MAX_STEPS = 4
    const TURN = 2 * Math.PI
    const tooltip = {box: null}

    const node = (tag, className, text) => {
        const created = document.createElement(tag)
        if (className) created.className = className
        if (text !== undefined && text !== null) created.textContent = text
        return created
    }

    const svgNode = (tag, attributes) => {
        const created = document.createElementNS(SVG, tag)
        for (const [name, value] of Object.entries(attributes)) created.setAttribute(name, value)
        return created
    }

    // ---- tooltip ----
    function hideTip() {
        if (tooltip.box) tooltip.box.hidden = true
    }

    // `lines` is a list of {value, label, tone}: the value first, then what it is.
    function showTip(mark, title, lines) {
        if (!tooltip.box) {
            tooltip.box = node('div', 'metricsTip')
            document.body.append(tooltip.box)
        }
        const box = tooltip.box
        box.replaceChildren(node('span', 'metricsTipTitle', title))
        for (const {value, label, tone} of lines) {
            const line = node('span', 'metricsTipLine')
            if (tone) line.append(node('span', `metricsTipKey metricsTone-${tone}`))
            line.append(node('strong', 'metricsTipValue', value), node('span', 'metricsTipLabel', label))
            box.append(line)
        }
        box.hidden = false
        const place = mark.getBoundingClientRect()
        const left = Math.min(window.innerWidth - box.offsetWidth - 8, Math.max(8, place.left + place.width / 2 - box.offsetWidth / 2))
        const above = place.top - box.offsetHeight - 8
        box.style.left = `${left}px`
        box.style.top = `${above > 8 ? above : Math.min(place.bottom + 8, window.innerHeight - box.offsetHeight - 8)}px`
    }

    function addTip(mark, title, lines) {
        mark.addEventListener('pointerenter', () => showTip(mark, title, lines))
        mark.addEventListener('pointerleave', hideTip)
        mark.addEventListener('focus', () => showTip(mark, title, lines))
        mark.addEventListener('blur', hideTip)
    }

    window.addEventListener('scroll', hideTip, {passive: true})
    window.addEventListener('hashchange', hideTip)

    // ---- parts that charts share ----
    // Round steps from 0 to at least `top`. `whole` keeps counts free of half steps.
    function scaleTo(top, whole) {
        const wanted = Math.max(top, whole ? 1 : 0.01) / MAX_STEPS
        const power = 10 ** Math.floor(Math.log10(wanted))
        const found = [1, 2, 5, 10].map(size => size * power).find(size => size >= wanted * 0.999)
        const step = whole ? Math.max(1, Math.ceil(found)) : found
        const steps = Math.max(1, Math.ceil(top / step - 0.001))
        return {at: value => 100 * value / (steps * step), ticks: Array.from({length: steps + 1}, (_, index) => index * step)}
    }

    function legendNode(series, shape) {
        const legend = node('p', 'metricsLegend')
        for (const {label, tone} of series) {
            const item = node('span', 'metricsLegendItem')
            item.append(node('span', `metricsLegend${shape} metricsTone-${tone}`), document.createTextNode(label))
            legend.append(item)
        }
        return legend
    }

    function gridNodes(scale, format) {
        return scale.ticks.flatMap(tick => {
            const line = node('span', tick ? 'metricsGridLine' : 'metricsGridLine metricsGridLineBase')
            line.style.bottom = `${scale.at(tick)}%`
            const label = node('span', 'metricsGridLabel', format(tick))
            label.style.bottom = `${scale.at(tick)}%`
            return [line, label]
        })
    }

    // Every value as a table, so that nothing needs the mouse.
    function table(headers, rows) {
        const details = node('details', 'metricsData')
        details.append(node('summary', 'metricsDataSummary', 'Show data'))
        const scroller = node('div', 'metricsDataScroller')
        const grid = node('table', 'metricsDataTable')
        const head = node('tr')
        headers.forEach((text, index) => {
            const cell = node('th', index ? 'metricsDataHead metricsDataHeadNumber' : 'metricsDataHead', text)
            cell.scope = 'col'
            head.append(cell)
        })
        const top = node('thead')
        top.append(head)
        const body = node('tbody')
        for (const values of rows) {
            const line = node('tr')
            values.forEach((value, index) => line.append(node('td', index ? 'metricsDataCell metricsDataCellNumber' : 'metricsDataCell', value)))
            body.append(line)
        }
        grid.append(top, body)
        scroller.append(grid)
        details.append(scroller)
        return details
    }

    // ---- lines ----
    // `bands` share the weeks but not the scale, so a small ratio isn't flattened by the counts:
    // [{title, whole, format, series: [{label, tone, values: [number or null]}]}]. `onPick(index)` runs on a click.
    // `ticks` are the short labels under the plot. Many weeks show only some of them, counted back from the last week.
    function lines({labels, ticks, bands, selected, emptyText, onPick}) {
        const figure = node('figure', 'metricsChart')
        figure.append(legendNode(bands.flatMap(band => band.series), 'Line'))
        const frame = node('div', 'metricsLines')
        const at = index => 100 * (index + 0.5) / labels.length
        const hover = node('div', 'metricsLinesHover')
        for (const band of bands) {
            const values = band.series.flatMap(series => series.values).filter(Number.isFinite)
            const scale = scaleTo(Math.max(0, ...values), band.whole)
            const plot = node('div', `metricsLinesPlot metricsLinesPlot-${band.height}`)
            plot.append(...gridNodes(scale, band.format))
            const drawing = svgNode('svg', {class: 'metricsLinesDrawing', viewBox: '0 0 100 100', preserveAspectRatio: 'none', 'aria-hidden': 'true'})
            plot.append(drawing)
            for (const series of band.series) {
                let path = ''
                series.values.forEach((value, index) => {
                    if (!Number.isFinite(value)) return
                    const joined = index > 0 && Number.isFinite(series.values[index - 1])
                    path += `${joined ? 'L' : 'M'}${at(index)} ${100 - scale.at(value)}`
                    const dot = node('span', `metricsLinesDot metricsTone-${series.tone}`)
                    dot.style.left = `${at(index)}%`
                    dot.style.bottom = `${scale.at(value)}%`
                    plot.append(dot)
                })
                drawing.append(svgNode('path', {d: path, class: `metricsLinesPath metricsStroke-${series.tone}`}))
            }
            frame.append(node('p', 'metricsLinesTitle', band.title), plot)
        }
        const every = Math.ceil(labels.length / 13)
        const everyNarrow = Math.ceil(labels.length / 5)
        labels.forEach((label, index) => {
            const column = node('button', `metricsLinesWeek${index === selected ? ' metricsLinesWeekSelected' : ''}`)
            column.type = 'button'
            const readout = bands.flatMap(band => band.series.map(series => ({
                value: Number.isFinite(series.values[index]) ? band.format(series.values[index]) : emptyText, label: series.label, tone: series.tone,
            })))
            column.setAttribute('aria-label', `${label}: ${readout.map(line => `${line.label} ${line.value}`).join(', ')}. Show this week.`)
            const back = labels.length - 1 - index
            if (back % every === 0 || back % everyNarrow === 0) {
                const only = back % everyNarrow ? ' metricsLinesWeekLabelWide' : back % every ? ' metricsLinesWeekLabelNarrow' : ''
                column.append(node('span', `metricsLinesWeekLabel${only}`, ticks[index]))
            }
            column.addEventListener('click', () => onPick(index))
            addTip(column, label, readout)
            hover.append(column)
        })
        frame.append(hover)
        figure.append(frame)
        const all = bands.flatMap(band => band.series.map(series => ({...series, format: band.format})))
        figure.append(table(['Week', ...all.map(series => series.label)],
            labels.map((label, index) => [label, ...all.map(series => (Number.isFinite(series.values[index]) ? series.format(series.values[index]) : emptyText))])))
        return figure
    }

    // ---- columns ----
    // groups: [{label, values: [number or null, one per series]}]
    function columns({groups, series, format, whole, emptyText, firstHeader}) {
        const figure = node('figure', 'metricsChart')
        if (series.length > 1) figure.append(legendNode(series, 'Swatch'))
        const values = groups.flatMap(group => group.values).filter(Number.isFinite)
        const scale = scaleTo(Math.max(0, ...values), whole)
        const plot = node('div', 'metricsColumns')
        plot.append(...gridNodes(scale, format))
        const names = node('div', 'metricsColumnsNames')
        for (const group of groups) {
            const slot = node('div', 'metricsColumnsGroup')
            group.values.forEach((value, index) => {
                const {label, tone} = series[index]
                const known = Number.isFinite(value)
                const text = known ? format(value) : emptyText
                const column = node('div', 'metricsColumn')
                column.tabIndex = 0
                column.setAttribute('role', 'img')
                column.setAttribute('aria-label', `${group.label}, ${label}: ${text}`)
                column.append(node('span', known ? 'metricsColumnValue' : 'metricsColumnValue metricsColumnValueEmpty', text))
                if (known) {
                    const bar = node('span', `metricsColumnBar metricsTone-${tone}`)
                    bar.style.height = `${scale.at(value)}%`
                    column.append(bar)
                }
                addTip(column, group.label, [{value: text, label, tone}])
                slot.append(column)
            })
            plot.append(slot)
            const name = node('span', 'metricsColumnsName')
            // Repo names may break after "_", not in the middle of a word.
            for (const piece of group.label.split(/(?<=_)/)) name.append(piece, node('wbr'))
            names.append(name)
        }
        figure.append(plot, names, table([firstHeader, ...series.map(item => item.label)],
            groups.map(group => [group.label, ...group.values.map(value => (Number.isFinite(value) ? format(value) : emptyText))])))
        return figure
    }

    // ---- pie ----
    // slices: [{label, value, tone}]. The key next to the pie holds each count and share.
    // Without `key`, a caption goes under the pie, and the page shows the key elsewhere.
    // `stacked` puts the key under the pie, for a narrow card. metrics.css undoes it where the card is wide.
    function pie({slices, name, key = true, caption = '', stacked = false}) {
        const total = slices.reduce((sum, slice) => sum + slice.value, 0)
        const share = value => `${Math.round(100 * value / total)}%`
        const figure = node('figure', `metricsChart metricsPie${key ? '' : ' metricsPieAlone'}${stacked ? ' metricsPieStacked' : ''}`)
        const drawing = svgNode('svg', {class: 'metricsPieDrawing', viewBox: '-102 -102 204 204', role: 'group', 'aria-label': name})
        let angle = -TURN / 4
        for (const {label, value, tone} of slices) {
            if (!value) continue
            const end = angle + TURN * value / total
            const point = turn => `${(100 * Math.cos(turn)).toFixed(3)} ${(100 * Math.sin(turn)).toFixed(3)}`
            const slice = value === total
                ? svgNode('circle', {r: 100})
                : svgNode('path', {d: `M0 0L${point(angle)}A100 100 0 ${end - angle > TURN / 2 ? 1 : 0} 1 ${point(end)}Z`})
            slice.setAttribute('class', `metricsPieSlice metricsFill-${tone}`)
            slice.setAttribute('tabindex', '0')
            slice.setAttribute('role', 'img')
            slice.setAttribute('aria-label', `${label}: ${value}, ${share(value)}`)
            addTip(slice, label, [{value: `${value}`, label: `of ${total} (${share(value)})`, tone}])
            drawing.append(slice)
            angle = end
        }
        if (!key) {
            figure.append(drawing, node('figcaption', 'metricsPieCaption', caption))
            return figure
        }
        const list = node('ul', stacked ? 'metricsPieKey metricsPieKeyRow' : 'metricsPieKey')
        for (const {label, value, tone} of slices) {
            const item = node('li', 'metricsPieKeyItem')
            const words = node('span', 'metricsPieKeyText')
            words.append(node('strong', 'metricsPieKeyValue', `${value} (${share(value)})`), node('span', 'metricsPieKeyLabel', label))
            item.append(node('span', `metricsLegendSwatch metricsTone-${tone}`), words)
            list.append(item)
        }
        figure.append(drawing, list)
        return figure
    }

    return {node, lines, columns, pie, hideTip}
})()
