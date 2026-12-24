'use strict'

// Metrics page. app.js calls MetricsPage.show(container) when #metrics opens and MetricsPage.hide() on every other view.
// The server sends one report per week plus "all" (see compute_report in metrics.py); this file only shows them.
const MetricsPage = (() => {
    const REFRESH_MS = 5 * 60 * 1000
    const SAFE_URL = /^https?:\/\//i
    const ALL = 'all'
    const NOT_RECORDED = 'not recorded'
    const CATEGORIES = {
        bug: 'Bug', missed_requirement: 'Missed requirement', design: 'Design', repo_rule: 'Repo rule', security: 'Security',
        performance: 'Performance', missing_test: 'Missing test', documentation: 'Documentation', out_of_scope: 'Out of scope',
    }
    const LEVELS = {architecture: 'Architecture', types_lint: 'Types or lint', test: 'Test', rule: 'Rule'}
    const DECISIONS = {open: 'Not decided', accepted: 'Accepted', rejected: 'Rejected', done: 'Done'}
    const RETRO_TABS = [
        ['top', 'Top 10', 'The most useful suggestions of the other three lists.'],
        ['conversation', 'Conversations', 'From what you asked for, corrected and repeated in your conversations.'],
        ['went_wrong', 'What went wrong', 'From the problems that keep coming back in the "What went wrong" section of the task reports.'],
        ['retro', 'Retro', 'From the sessions with the most interruptions, failed or denied steps and expensive steps, and from each /retro that you run yourself.'],
    ]
    const SIZE_TONES = {Tiny: 'tiny', Small: 'small', Medium: 'medium', Large: 'large', Canceled: 'canceled'}
    const page = {container: null, open: false, timer: null, request: 0, controller: null, loading: false,
        payload: null, loadedAt: 0, failure: null, unsaved: '', built: false, tab: 'summary', retro: 'top', period: null}
    const parts = {}
    const {node} = MetricsChart

    // ---- text ----
    const formatTime = iso => {
        const date = new Date(iso)
        if (!iso || Number.isNaN(date.getTime())) return ''
        return date.toLocaleString(undefined, {month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'})
    }
    // "2026-11-30" is a calendar day, so it must not move with the time zone.
    const dayOf = (iso, plus = 0) => {
        const [year, month, day] = iso.split('-').map(Number)
        return new Date(year, month - 1, day + plus).toLocaleDateString(undefined, {month: 'short', day: 'numeric'})
    }
    const weekName = iso => `${dayOf(iso)} – ${dayOf(iso, 6)}`
    const count = (number, one, many = `${one}s`) => `${number} ${number === 1 ? one : many}`
    const share = (part, whole) => (whole ? `${Math.round(100 * part / whole)}%` : '–')
    const whole = value => String(Math.round(value))
    const decimals = value => (value ? value.toFixed(2) : '0')
    const money = value => `$${value >= 100 ? Math.round(value) : value.toFixed(2)}`
    const tokens = value => (value >= 1e6 ? `${(value / 1e6).toFixed(1)}M` : value >= 1000 ? `${Math.round(value / 1000)}k` : whole(value))
    const minutes = value => (value < 60 ? `${Math.round(value)} min` : `${Math.floor(value / 60)} h ${Math.round(value % 60)} min`)
    const periodName = () => (page.period === ALL ? 'the recorded weeks' : weekName(page.period))
    const startText = kind => {
        const start = page.payload.recordedFrom[kind]
        return start ? `The first recorded week is ${weekName(start)}.` : 'Nothing is recorded yet.'
    }

    // ---- building blocks ----
    // `wide` fills the row. `double` takes two of the four columns that the Summary has on a wide screen.
    function card(title, {wide = false, double = false, note = ''} = {}) {
        const box = node('article', `metricsCard${wide ? ' metricsCardWide' : ''}${double ? ' metricsCardDouble' : ''}`)
        box.append(node('h3', 'metricsCardTitle', title))
        if (note) box.append(node('p', 'metricsCardNote', note))
        return box
    }

    const empty = text => node('p', 'metricsCardEmpty', text)

    function tile(label, value, detail) {
        const box = node('article', 'metricsTile')
        box.append(node('h3', 'metricsTileLabel', label), node('p', 'metricsTileValue', value), node('p', 'metricsTileDetail', detail))
        return box
    }

    function linkOr(text, href, className) {
        if (!SAFE_URL.test(href || '')) return node('span', className, text)
        const link = node('a', `${className} metricsLink`, text)
        link.href = href
        link.target = '_blank'
        link.rel = 'noopener noreferrer'
        return link
    }

    // `rows` hold text or nodes. Numeric columns are named in `numbers`.
    function tableOf(headers, rows, numbers = []) {
        const scroller = node('div', 'metricsTableScroller')
        const grid = node('table', 'metricsTable')
        const top = node('thead')
        const head = node('tr')
        headers.forEach((text, index) => {
            const cell = node('th', numbers.includes(index) ? 'metricsTableHead metricsTableHeadNumber' : 'metricsTableHead', text)
            cell.scope = 'col'
            head.append(cell)
        })
        top.append(head)
        const body = node('tbody')
        for (const row of rows) {
            const line = node('tr')
            row.forEach((value, index) => {
                const cell = node('td', numbers.includes(index) ? 'metricsTableCell metricsTableCellNumber' : 'metricsTableCell')
                cell.append(value)
                line.append(cell)
            })
            body.append(line)
        }
        grid.append(top, body)
        scroller.append(grid)
        return scroller
    }

    function prCell(pr) {
        const cell = node('span', 'metricsPr')
        cell.append(linkOr(`PR ${pr.pr}`, pr.href, 'metricsPrNumber'), node('span', 'metricsPrRepo', pr.repo))
        return cell
    }

    const stateText = pr => ({merged: 'Merged since', open: 'Still open', closed: 'Closed without a merge'}[pr.state] || '')

    function titleCell(pr) {
        const cell = node('span', 'metricsPr')
        cell.append(node('span', 'metricsPrTitle', pr.title || 'No title'), node('span', 'metricsPrRepo', stateText(pr)))
        return cell
    }

    // ---- tabs ----
    // The sizes of the closed tasks: one pie for the period and one for the week before, with one key that compares them.
    function sizesCard() {
        const {weeks, reports} = page.payload
        const before = weeks[weeks.indexOf(page.period) - 1]
        const periods = [[page.period === ALL ? 'All weeks' : 'This week', page.period]]
        if (page.period !== ALL) periods.push(['The week before', before])
        const box = card('Task sizes', {wide: true, note: 'The tasks that were closed, by size. A canceled task counts as Canceled, whatever its size.'})
        const row = node('div', 'metricsSizes')
        const columns = periods.map(([label, period]) => {
            const report = period ? reports[period].cost : {}
            const caption = period && period !== ALL ? `${label}, ${weekName(period)}` : label
            const known = !report.failed && report.closed
            if (known) {
                row.append(MetricsChart.pie({name: `${caption}: ${count(report.closed, 'task')}`, key: false, caption, slices: report.sizes.map(size => (
                    {label: size.label, value: size.closed, tone: SIZE_TONES[size.label] || 'none'}))}))
            } else {
                const gap = node('div', 'metricsSizesGap')
                gap.append(node('p', 'metricsSizesGapText', report.failed || (period ? 'No task was closed.' : 'There is no earlier week.')),
                    node('p', 'metricsPieCaption', caption))
                row.append(gap)
            }
            return {label: caption, sizes: known ? report.sizes : [], closed: report.closed}
        })
        const labels = [...new Set(columns.flatMap(column => column.sizes.map(size => size.label)))]
        if (labels.length) {
            const order = [...Object.keys(SIZE_TONES), 'Not sized']
            labels.sort((a, b) => order.indexOf(a) - order.indexOf(b))
            const key = node('div', 'metricsSizesKey')
            key.append(tableOf(['Size', ...columns.map(column => column.label)], labels.map(label => {
                const name = node('span', 'metricsSizesName')
                name.append(node('span', `metricsLegendSwatch metricsTone-${SIZE_TONES[label] || 'none'}`), label)
                return [name, ...columns.map(column => {
                    const size = column.sizes.find(item => item.label === label)
                    return size ? `${size.closed} (${share(size.closed, column.closed)})` : '–'
                })]
            }), columns.map((_, index) => index + 1)))
            row.append(key)
        }
        box.append(row)
        return box
    }

    function autoMergeCard(report, stacked = false) {
        const box = card('PRs marked for auto-merge', {note: 'The tripwire stops a tiny or small PR that needs your review, for example because it adds a package.'})
        if (report.failed) box.append(empty(report.failed))
        else if (!report.recorded) box.append(empty(`Merge decisions were not recorded in ${periodName()}. ${startText('gate')}`))
        else {
            box.append(report.merged + report.stopped ? MetricsChart.pie({name: 'PRs marked for auto-merge', stacked, slices: [
                {label: 'Merged automatically', value: report.merged, tone: 'main'},
                {label: 'Stopped by the tripwire', value: report.stopped, tone: 'second'},
            ]}) : empty(`No PR was marked for auto-merge in ${periodName()}.`))
        }
        return box
    }

    function handReviewCard(report, stacked = false) {
        const box = card('Tasks that you reviewed by hand', {note: 'Closed tasks, by whether you asked for a change. Canceled tasks are left out.'})
        if (report.failed) box.append(empty(report.failed))
        else if (!report.recorded) box.append(empty(`Your change requests were not recorded in ${periodName()}. ${startText('change')}`))
        else {
            box.append(report.changed + report.clean ? MetricsChart.pie({name: 'Tasks that you reviewed by hand', stacked, slices: [
                {label: 'Needed a change', value: report.changed, tone: 'second'},
                {label: 'No change needed', value: report.clean, tone: 'third'},
            ]}) : empty(`You reviewed no closed task by hand in ${periodName()}.`))
        }
        return box
    }

    // Four numbers under the paragraph, each with the week before.
    function keyNumbers() {
        const {weeks, trend, reports, averagePerCommit} = page.payload
        const index = weeks.indexOf(page.period)
        const averageCost = period => {
            const cost = reports[period].cost
            return cost.measured ? cost.list.reduce((sum, task) => sum + task.cost, 0) / cost.measured : null
        }
        const all = page.period === ALL
        const now = all
            ? {tasks: reports[ALL].cost.closed, errors: reports[ALL].errors.recorded ? reports[ALL].errors.errors : null, perCommit: averagePerCommit, cost: averageCost(ALL)}
            : {...trend[index], cost: averageCost(page.period)}
        const before = index > 0 ? {...trend[index - 1], cost: averageCost(weeks[index - 1])} : null
        const show = (value, format) => (value === null || value === undefined ? '–' : format(value))
        const box = node('div', 'metricsStats')
        for (const [label, key, format] of [['Tasks closed', 'tasks', String], ['Errors', 'errors', String],
            ['Errors per commit', 'perCommit', decimals], ['Average cost of a task', 'cost', money]]) {
            const stat = node('div', 'metricsStat')
            const detail = all ? 'All weeks' : !before ? 'No earlier week' : before[key] === null || before[key] === undefined ? `${key === 'errors' ? 'Not recorded' : 'No value'} the week before` : `${format(before[key])} the week before`
            stat.append(node('p', 'metricsStatLabel', label), node('p', 'metricsStatValue', show(now[key], format)), node('p', 'metricsStatDetail', detail))
            box.append(stat)
        }
        return box
    }

    // It shows numbers of other tabs, so it has no report of its own.
    function summaryTab() {
        const {merge, reviews, overview} = page.payload.reports[page.period]
        const text = card(page.period === ALL ? 'All weeks in short' : 'The week in short', {double: true, note: page.period === ALL ? '' : weekName(page.period)})
        text.append(node('p', 'metricsOverview', overview.text || overview.failed), keyNumbers())
        return [text, autoMergeCard(merge, true), handReviewCard(reviews, true), sizesCard()]
    }

    function trendCard() {
        const {trend, weeks} = page.payload
        const box = card('Tasks and errors per week', {wide: true, note: 'Each point is one week, with the date of its Monday. Click a week to show it on the whole page.'})
        box.append(MetricsChart.lines({
            labels: weeks.map(weekName),
            ticks: weeks.map(week => dayOf(week)),
            selected: weeks.indexOf(page.period),
            emptyText: 'no value',
            onPick: index => pickPeriod(weeks[index]),
            bands: [
                {title: 'Count', height: 'tall', whole: true, format: whole, series: [
                    {label: 'Tasks closed', tone: 'main', values: trend.map(week => week.tasks)},
                    {label: 'Errors', tone: 'second', values: trend.map(week => week.errors)},
                ]},
                {title: 'Errors per task', height: 'low', whole: false, format: decimals, series: [
                    {label: 'Errors per task', tone: 'third', values: trend.map(week => week.perTask)},
                ]},
            ],
        }))
        box.append(node('p', 'metricsCardNote', `${startText('errors')} Errors per task has no value in a week without closed tasks.`))
        return box
    }

    function errorLine(error) {
        const line = node('details', 'metricsError')
        const summary = node('summary', 'metricsErrorLine')
        const where = error.where.join(', ') + (error.more ? ` and ${error.more} more` : '')
        summary.append(node('span', 'metricsErrorCount', `${error.count}×`), node('span', 'metricsErrorCell metricsErrorTitle', error.title),
            node('span', 'metricsErrorCell', where || 'Place not logged'), node('span', 'metricsErrorCell', error.why))
        line.append(summary)
        const more = node('p', 'metricsErrorMore', error.type)
        if (SAFE_URL.test(error.href)) more.append(' · ', linkOr('Open on GitHub', error.href, 'metricsErrorLink'))
        line.append(more)
        return line
    }

    function errorsTab(report) {
        const {payload} = page
        const index = payload.weeks.indexOf(page.period)
        const current = payload.trend[index]
        const previous = payload.trend[index - 1]
        const tileOf = (label, week, missing) => {
            if (!week) return tile(label, '–', missing)
            if (week.errors === null) return tile(label, '–', `Errors were not recorded in ${weekName(week.week)}.`)
            const commits = payload.reports[week.week].errors.commits
            if (!commits) return tile(label, '–', `No commits in ${weekName(week.week)}.`)
            return tile(label, decimals(week.perCommit), `${count(week.errors, 'error')} in ${count(commits, 'commit')}, ${weekName(week.week)}`)
        }
        const all = payload.reports[ALL].errors
        const tiles = node('div', 'metricsTiles')
        tiles.append(
            tileOf('Errors per commit, this week', current, 'Choose one week to see this number.'),
            tileOf('Errors per commit, the week before', previous, page.period === ALL ? 'Choose one week to see this number.' : 'There is no earlier week.'),
            tile('Errors per commit, average', payload.averagePerCommit === null ? '–' : decimals(payload.averagePerCommit),
                `${count(all.errors, 'error')} in ${count(all.commits, 'commit')}, all recorded weeks`),
        )
        const list = card('Errors, most frequent first', {wide: true, note: 'Errors that occurred equally often are in order of importance. Click a line to read all of it.'})
        if (!report.recorded) list.append(empty(`Errors were not recorded in ${periodName()}. ${startText('errors')}`))
        else if (!report.list.length) list.append(empty(`No errors in ${periodName()}.`))
        else {
            const head = node('div', 'metricsErrorLine metricsErrorHead')
            head.append(...['Times', 'Error', 'Where', 'Why it matters'].map(text => node('span', 'metricsErrorCell', text)))
            list.append(head, ...report.list.map(errorLine))
        }
        const types = card('Errors by type')
        const repos = card('Errors and commits per repo')
        if (report.recorded) {
            types.append(MetricsChart.columns({
                groups: report.types.map(type => ({label: type.label, values: [type.count]})),
                series: [{label: 'Errors', tone: 'second'}], format: whole, whole: true, emptyText: NOT_RECORDED, firstHeader: 'Type',
            }))
            repos.append(MetricsChart.columns({
                groups: report.repos.map(repo => ({label: repo.label, values: [repo.errors, repo.commits]})),
                series: [{label: 'Errors', tone: 'second'}, {label: 'Commits', tone: 'main'}],
                format: whole, whole: true, emptyText: NOT_RECORDED, firstHeader: 'Repo',
            }))
        } else {
            for (const box of [types, repos]) box.append(empty(`Errors were not recorded in ${periodName()}.`))
        }
        return [tiles, trendCard(), list, types, repos]
    }

    function mergeTab(report) {
        const chart = autoMergeCard(report)
        const stopped = card('PRs that the tripwire stopped', {wide: true})
        if (!report.recorded) stopped.append(empty(`Merge decisions were not recorded in ${periodName()}. ${startText('gate')}`))
        else {
            stopped.append(report.list.length
                ? tableOf(['PR', 'What it is', 'Why it was stopped'], report.list.map(pr => [prCell(pr), titleCell(pr), pr.reason]))
                : empty(`The tripwire stopped no PR in ${periodName()}.`))
        }
        const repos = card('Auto-merge and review per repo', {note: 'The small numbers show the PRs behind each percentage.'})
        const cell = (part, all, known) => {
            const box = node('span', 'metricsShare')
            box.append(node('strong', 'metricsShareValue', known ? share(part, all) : '–'),
                node('span', 'metricsShareDetail', !known ? NOT_RECORDED : all ? `${part} of ${all}` : 'no PRs'))
            return box
        }
        repos.append(tableOf(['Repo', 'Auto-merged', 'Your review asked for a change'], report.repos.map(repo => [
            repo.label, cell(repo.merged, repo.marked, report.recorded), cell(repo.changed, repo.human, report.changesRecorded),
        ]), [1, 2]))
        if (!report.changesRecorded) repos.append(node('p', 'metricsCardNote', `Your change requests were not recorded in ${periodName()}. ${startText('change')}`))
        return [chart, repos, stopped]
    }

    function reviewsTab(report) {
        const chart = card('Tasks closed, by what your review asked for')
        const list = card('PRs that you sent back for changes', {wide: true})
        if (!report.recorded) {
            for (const box of [chart, list]) box.append(empty(`Your change requests were not recorded in ${periodName()}. ${startText('change')}`))
        } else {
            chart.append(report.tasks ? MetricsChart.pie({name: 'Tasks closed', slices: [
                {label: 'You requested a change', value: report.changed, tone: 'second'},
                {label: 'You reviewed it, no change', value: report.clean, tone: 'third'},
                {label: 'Did not need your review', value: report.unseen, tone: 'main'},
                ...(report.canceled ? [{label: 'Canceled', value: report.canceled, tone: 'canceled'}] : []),
            ]}) : empty(`No task was closed in ${periodName()}.`))
            list.append(report.list.length
                ? tableOf(['PR', 'What it is', 'Why it could not merge', 'Type of mistake'], report.list.map(pr => [
                    prCell(pr), titleCell(pr), pr.reason, node('span', 'metricsTag', CATEGORIES[pr.category] || 'Not classified')]))
                : empty(`You requested no changes in ${periodName()}.`))
        }
        const loops = card('Review loops until a PR passed', {note: 'A PR that passes its first review has 1 loop. Each rejection, by an agent or by you, adds 1.'})
        if (report.loops.average === null) loops.append(empty(`No PR with a logged review passed in ${periodName()}.`))
        else {
            loops.append(node('p', 'metricsBigNumber', report.loops.average.toFixed(1)), node('p', 'metricsCardNote', `Average of ${count(report.loops.list.length, 'PR')}`))
            loops.append(tableOf(['PR', 'What it is', 'Loops'], report.loops.list.map(pr => [prCell(pr), pr.title || 'No title', String(pr.loops)]), [2]))
        }
        return [chart, loops, list]
    }

    function costTab(report) {
        if (!report.closed) {
            const none = card('Time and cost by task size', {wide: true})
            none.append(empty(`No task was closed in ${periodName()}.`))
            return [none]
        }
        const known = value => value !== null
        const chartOf = (title, key, label, format, isWhole) => {
            const box = card(title)
            box.append(MetricsChart.columns({
                groups: report.sizes.map(size => ({label: size.label, values: [size[key]]})),
                series: [{label, tone: 'main'}], format, whole: isWhole, emptyText: 'no data', firstHeader: 'Size',
            }))
            return box
        }
        const canceledText = report.canceled ? ` ${report.canceled} of the closed tasks ${report.canceled === 1 ? 'was' : 'were'} canceled. Canceled tasks have their own group, whatever their size.` : ''
        const sizes = card('By task size', {wide: true, note: `${report.measured} of ${count(report.closed, 'closed task')} could be measured from the Claude logs.${canceledText}`})
        sizes.append(tableOf(['Size', 'Tasks closed', 'Measured', 'Average time', 'Average cost', 'Average tokens', 'Total cost'], report.sizes.map(size => [
            size.label, String(size.closed), String(size.measured), known(size.minutes) ? minutes(size.minutes) : '–', known(size.cost) ? money(size.cost) : '–',
            known(size.tokens) ? tokens(size.tokens) : '–', known(size.totalCost) ? money(size.totalCost) : '–',
        ]), [1, 2, 3, 4, 5, 6]))
        sizes.append(node('p', 'metricsCardNote', 'Time is the time that agents worked, without the time that a task waited for you. Cost is an estimate at API prices, not your bill. Tasks done together share their time and cost equally.'))
        const cards = [chartOf('Average working time', 'minutes', 'Minutes', whole, true), chartOf('Average cost', 'cost', 'US dollars', money, false), sizes]
        if (report.list.length) {
            const tasks = card('Each measured task, most expensive first', {wide: true})
            tasks.append(tableOf(['Task', 'Size', 'Time', 'Cost', 'Tokens'], report.list.map(task => {
                const link = node('a', 'metricsLink', `${task.code} ${task.title}`.trim())
                link.href = `#task/${encodeURIComponent(task.id)}`
                return [link, task.size || '–', minutes(task.minutes), money(task.cost), tokens(task.tokens)]
            }), [2, 3, 4]))
            cards.push(tasks)
        }
        return cards
    }

    // One Opus agent writes each list and another one ranks it (retro.py). The Top 10 takes its suggestions from the three lists.
    function retroTab(report) {
        const [, label, note] = RETRO_TABS.find(([name]) => name === page.retro)
        const bar = tabBar(RETRO_TABS, {label: 'Retro', id: 'retro', panel: 'retro-panel', isSmall: true, pick: pickRetro})
        markTabs(bar.tabs, page.retro)
        const box = card(label, {wide: true, note})
        box.id = 'retro-panel'
        box.setAttribute('role', 'tabpanel')
        box.setAttribute('aria-labelledby', `retro-tab-${page.retro}`)
        const {run} = report
        if (run) {
            const cost = run.cost ? ` Estimated cost: ${money(run.cost)}.` : ''
            box.append(node('p', 'metricsCardNote', `The last weekly run was on ${formatTime(run.at)}, for everything since ${formatTime(run.since)}.${cost}`))
        }
        const found = report.lists[page.retro]
        if (!found.length) {
            box.append(empty(run ? 'The weekly run found nothing for this list.' : `There are no suggestions in ${periodName()}. The weekly run saves them, on Monday or the first day after it that this computer is on.`))
        }
        const groups = [...new Set(found.map(item => item.group))]
        for (const group of groups) {
            const name = group.includes('T') ? `Weekly run of ${formatTime(group)}` : `Saved by /retro on ${dayOf(group)}`
            if (groups.length > 1) box.append(node('h4', 'metricsRetroGroup', name))
            const list = node('ol', 'metricsRetroList')
            list.append(...found.filter(item => item.group === group).map(retroItem))
            box.append(list)
        }
        bar.element.classList.add('metricsCardWide')
        return [bar.element, box]
    }

    function retroItem(item) {
        const line = node('li', `metricsRetroItem${['rejected', 'done'].includes(item.status) ? ' metricsRetroItemClosed' : ''}`)
        const text = node('div', 'metricsRetroText')
        text.append(node('p', 'metricsRetroTitle', item.suggestion))
        if (item.why) text.append(node('p', 'metricsRetroWhy', item.why))
        const tags = node('p', 'metricsRetroTags')
        if (page.retro === 'top') tags.append(node('span', 'metricsTag', `From ${RETRO_TABS.find(([name]) => name === item.list)[1]}`))
        else if (item.top) tags.append(node('span', 'metricsTag', `Top 10: number ${item.top}`))
        if (item.level) tags.append(node('span', 'metricsTag', LEVELS[item.level] || item.level))
        if (item.repo) tags.append(node('span', 'metricsTag', item.repo))
        if (tags.childElementCount) text.append(tags)
        if (item.fix || item.evidence) {
            const more = node('details', 'metricsRetroMore')
            more.append(node('summary', 'metricsRetroMoreSummary', 'Fix and evidence'))
            for (const [name, value] of [['Fix', item.fix], ['Evidence', item.evidence]]) {
                if (value) more.append(node('p', 'metricsRetroMoreName', name), node('p', 'metricsRetroMoreText', value))
            }
            text.append(more)
        }
        const place = page.retro === 'top' ? item.top : item.rank
        line.append(node('span', 'metricsRetroPlace', place ? String(place) : '–'), text)
        if (item.id) line.append(decisionSelect(item))
        return line
    }

    function decisionSelect(item) {
        const select = node('select', 'metricsRetroStatus')
        select.setAttribute('aria-label', `Your decision on: ${item.suggestion}`)
        select.append(...Object.entries(DECISIONS).map(([value, label]) => {
            const option = node('option', '', label)
            option.value = value
            return option
        }))
        select.value = item.status
        let isSaving = false
        // The arrow keys change the value step by step. One save runs at a time, and the last value wins.
        select.addEventListener('change', async () => {
            if (isSaving) return
            isSaving = true
            while (select.value !== item.status) await saveDecision(item, select)
            isSaving = false
        })
        return select
    }

    async function saveDecision(item, select) {
        const status = select.value
        try {
            const response = await fetch('/api/events', {
                method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({kind: 'retro_status', id: item.id, status}),
            })
            const data = await response.json().catch(() => ({}))
            if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`)
            item.status = status
            // The same suggestion is in the Top 10, in its own list and in "All weeks".
            for (const report of Object.values(page.payload.reports)) {
                for (const other of Object.values(report.retro.lists || {}).flat()) {
                    if (other.id === item.id) other.status = status
                }
            }
            page.unsaved = ''
            select.closest('.metricsRetroItem').classList.toggle('metricsRetroItemClosed', ['rejected', 'done'].includes(status))
        } catch (error) {
            select.value = item.status
            page.unsaved = `Your decision was not saved: ${error.message}.`
        }
        renderHeader()
    }

    const TABS = [
        ['summary', 'Summary', summaryTab], ['errors', 'Errors', errorsTab], ['merge', 'Auto-merge', mergeTab], ['reviews', 'Reviews', reviewsTab],
        ['cost', 'Time and cost', costTab], ['retro', 'Retro', retroTab],
    ]

    // ---- page ----
    function pickPeriod(period) {
        page.period = period
        MetricsChart.hideTip()
        renderControls()
        renderBody()
    }

    function pickTab(name, focus = false) {
        page.tab = name
        MetricsChart.hideTip()
        renderControls()
        renderBody()
        if (focus) parts.tabs.get(name).focus()
    }

    function pickRetro(name, focus = false) {
        page.retro = name
        renderBody()
        // The tabs are drawn again with the body, so the focus must go back to the picked one.
        document.getElementById(`retro-tab-${name}`).focus({preventScroll: !focus})
    }

    // A row of tabs. `tabs` start with [name, label], and `pick(name, focus)` opens one.
    function tabBar(tabs, {label, id, panel, pick, isSmall = false}) {
        const bar = node('div', 'metricsTabs')
        bar.setAttribute('role', 'tablist')
        bar.setAttribute('aria-label', label)
        const nodes = new Map(tabs.map(([name, text]) => {
            const tab = node('button', `metricsTab${isSmall ? ' metricsTabSmall' : ''}`, text)
            tab.type = 'button'
            tab.id = `${id}-tab-${name}`
            tab.setAttribute('role', 'tab')
            tab.setAttribute('aria-controls', panel)
            tab.addEventListener('click', () => pick(name))
            bar.append(tab)
            return [name, tab]
        }))
        bar.addEventListener('keydown', event => {
            const names = [...nodes.keys()]
            const index = names.findIndex(name => nodes.get(name).getAttribute('aria-selected') === 'true')
            const target = {ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: names.length - 1}[event.key]
            if (target === undefined) return
            event.preventDefault()
            pick(names[(target + names.length) % names.length], true)
        })
        return {element: bar, tabs: nodes}
    }

    function markTabs(tabs, picked) {
        for (const [name, tab] of tabs) {
            const active = name === picked
            tab.classList.toggle('metricsTabActive', active)
            tab.setAttribute('aria-selected', String(active))
            tab.tabIndex = active ? 0 : -1
        }
    }

    function stepNode(label, text, step) {
        const button = node('button', 'button ghost small metricsStep', text)
        button.type = 'button'
        button.setAttribute('aria-label', label)
        button.addEventListener('click', () => {
            const {weeks} = page.payload
            pickPeriod(weeks[weeks.indexOf(page.period) + step])
        })
        return button
    }

    function build() {
        const bar = tabBar(TABS, {label: 'Metrics', id: 'metrics', panel: 'metrics-panel', pick: pickTab})
        parts.tabs = bar.tabs
        parts.week = node('select', 'metricsWeek')
        parts.week.setAttribute('aria-label', 'Week')
        parts.week.addEventListener('change', () => pickPeriod(parts.week.value))
        parts.before = stepNode('Previous week', '←', -1)
        parts.after = stepNode('Next week', '→', 1)
        parts.status = node('p', 'metricsHeaderStatus')
        parts.status.setAttribute('role', 'status')
        parts.refresh = node('button', 'button ghost small', 'Refresh')
        parts.refresh.type = 'button'
        parts.refresh.addEventListener('click', () => load(true))
        const header = node('div', 'metricsHeader')
        header.append(parts.before, parts.week, parts.after, parts.status, parts.refresh)
        parts.notice = node('p', 'metricsNotice')
        parts.notice.setAttribute('role', 'status')
        parts.body = node('div', 'metricsBody')
        parts.body.id = 'metrics-panel'
        parts.body.setAttribute('role', 'tabpanel')
        parts.root = node('div', 'metricsPage')
        parts.root.append(bar.element, header, parts.notice, parts.body)
        page.container.replaceChildren(parts.root)
        page.built = true
    }

    function renderControls() {
        const {payload} = page
        markTabs(parts.tabs, page.tab)
        parts.body.setAttribute('aria-labelledby', `metrics-tab-${page.tab}`)
        const weeks = payload ? payload.weeks : []
        const options = [...weeks].reverse().map(week => [week, weekName(week)])
        if (payload) options.push([ALL, 'All weeks'])
        parts.week.replaceChildren(...options.map(([value, text]) => {
            const option = node('option', '', text)
            option.value = value
            return option
        }))
        parts.week.value = page.period
        parts.week.disabled = !payload
        const index = weeks.indexOf(page.period)
        parts.before.disabled = index < 1
        parts.after.disabled = index < 0 || index === weeks.length - 1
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
        if (page.unsaved) notes.push(page.unsaved)
        if (payload && payload.stale) notes.push(`The GitHub data is out of date.${payload.error ? ` ${payload.error}` : ''}`)
        else if (payload && payload.error) notes.push(payload.error)
        parts.notice.textContent = notes.join(' ')
        parts.notice.hidden = !notes.length
    }

    function renderBody() {
        if (!page.payload) {
            parts.body.replaceChildren(node('p', 'metricsEmpty', page.failure ? 'No metrics to show.' : 'Loading metrics…'))
            return
        }
        const report = page.payload.reports[page.period][page.tab] || {}
        const draw = TABS.find(([name]) => name === page.tab)[2]
        parts.body.classList.toggle('metricsBodySummary', page.tab === 'summary')
        parts.body.replaceChildren(...(report.failed ? [node('p', 'metricsEmpty', report.failed)] : draw(report)))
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
            if (!data.reports) throw new Error('the server runs an older version, so restart Highground')
            if (request !== page.request || !page.open) return
            // Drawing the same data again would close the open details and take the focus away.
            const shown = ({weeks, trend, recordedFrom, reports}) => JSON.stringify([weeks, trend, recordedFrom, reports])
            const isSame = Boolean(page.payload) && shown(page.payload) === shown(data)
            if (isSame) data.reports = page.payload.reports
            page.payload = data
            page.failure = null
            page.loadedAt = Date.now()
            if (!data.reports[page.period]) page.period = data.defaultWeek
            renderControls()
            if (!isSame) renderBody()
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
            else if (!container.contains(parts.root)) container.replaceChildren(parts.root)
            renderControls()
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
