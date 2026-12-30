import Charts
import SwiftUI

// MARK: - 리뷰 한 건

struct RunDetailView: View {
    @Environment(BotStore.self) private var store
    let run: RunRecord
    @State private var draft: String?
    @State private var people: ReviewPeople?
    @State private var showDetails = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                head
                if run.wasSkipped { skippedBox }
                if run.failed { failureBox }
                if run.movedOn { movedOnBox }
                if run.partial { partialBox }
                if let event = run.event, DraftPayload.events.contains(event) {
                    Picker("리뷰 보기", selection: $showDetails) {
                        Text("검토 보고서").tag(false)
                        Text("실행 상세").tag(true)
                    }
                    .pickerStyle(.segmented)
                    .labelsHidden()

                    if !showDetails {
                        ReviewReportView(reportEvent: event, rationale: run.decision?.summary ?? run.reason,
                                         decision: run.decision, report: run.report, reviewBody: run.reviewBody ?? draft,
                                         recordedVerification: run.runtime?.verification,
                                         repository: run.repo, revision: run.sha)
                    }
                }
                if showDetails || !DraftPayload.events.contains(run.event ?? "") {
                    if let decision = run.decision { decisionBox(decision) }
                    else if let reason = run.reason, !reason.isEmpty { verdictBox(reason) }
                    if let summary = run.summary, !summary.isEmpty {
                        section("리뷰어 요약") { Markdown(text: summary) }
                    }
                    if let draft { section("초안") { Markdown(text: draft) } }
                    meta
                }
            }
            .padding(20)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .defaultScrollAnchor(.top)
        .task(id: run.id) {
            draft = loadDraft()
            showDetails = false
            people = nil
            guard let repo = run.repo, let number = run.number, let account = run.account,
                  run.author == nil || (run.requestedBy == nil && run.requestedAt != nil) else { return }
            var args = [BotPaths.executable.path, "review-people", "\(repo)#\(number)", account]
            if let at = run.requestedAt { args += ["--requested-at", at] }
            let result = await Shell.run(args, cwd: BotPaths.root.path)
            guard !Task.isCancelled else { return }
            people = try? JSONDecoder().decode(ReviewPeople.self, from: Data(result.output.utf8))
        }
    }

    private var head: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text(run.prLabel).f(.title2, .semibold)
                if run.wasSkipped { Text("건너뜀").f(.caption).foregroundStyle(.orange) }
                else if run.failed { Text("실패").f(.caption).foregroundStyle(.red) }
                else if run.movedOn { Text("다시 리뷰").f(.caption).foregroundStyle(.orange) }
                else { EventBadge(event: run.event) }
                if run.degraded == true {
                    Text("강등 게시").f(.caption2).foregroundStyle(.orange)
                }
                Spacer()
                if let repo = run.repo, let n = run.number {
                    Button {
                        if let url = URL(string: "https://github.com/\(repo)/pull/\(n)") {
                            NSWorkspace.shared.open(url)
                        }
                    } label: { Label("GitHub 에서 열기", systemImage: "arrow.up.forward.square") }
                        .buttonStyle(.bordered).controlSize(.small)
                }
            }
            if let t = run.title, !t.isEmpty {
                Text(t).f(.callout).foregroundStyle(.secondary)
            }
            HStack(spacing: 12) {
                Label("작성자 · \(run.author ?? people?.author ?? "확인 안 됨")", systemImage: "person")
                Label("요청자 · \(run.requestedBy ?? people?.requestedBy ?? "확인 안 됨")", systemImage: "person.badge.plus")
            }
            .f(.caption).foregroundStyle(.secondary)
            HStack(spacing: 12) {
                stat("인라인", "\(run.inline ?? 0)")
                stat("본문", "\(run.demoted ?? 0)")
                stat("버려짐", "\(run.dropped ?? 0)")
                if let l = run.lostAnchors { stat("앵커 유실", "\(l)") }
                stat("게시", (run.posted ?? false) ? "예" : "아니오")
            }
            .padding(.top, 2)
        }
    }

    private func stat(_ label: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 1) {
            Text(label).f(.caption2).foregroundStyle(.secondary)
            Text(value).f(.callout, .medium, digits: true)
        }
    }

    private var skippedBox: some View {
        box(.orange, "너무 커서 리뷰하지 않았습니다",
            (run.skipped ?? "")
            + "\n\n터미널에서 `review-bot review \(run.repo ?? "")#\(run.number ?? 0) --force-size` "
            + "로 상한을 무시하고 볼 수 있습니다. 그 경우 diff 가 프롬프트에 다 들어가지 "
            + "못하면 일부 파일은 리뷰어가 워크트리에서 직접 읽습니다.")
    }

    private var failureBox: some View {
        box(.red, "리뷰가 실패했습니다", run.error ?? "")
    }

    private var movedOnBox: some View {
        box(.orange, "리뷰 도중 커밋이 바뀌어 중단했습니다 — 다음 틱에 새 head 로 다시 리뷰합니다",
            run.error ?? "")
    }

    private var partialBox: some View {
        box(.orange, "리뷰어 실행 오류 — 보완 여부는 최종 판정을 확인하세요",
            (run.agentErrors ?? []).joined(separator: "\n"))
    }

    private func verdictBox(_ reason: String) -> some View {
        box(.blue, "판정", reason)
    }

    private func decisionBox(_ decision: DecisionRecord) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 6) {
                Text("AI 판정").f(.caption)
                if let event = decision.judgeEvent { EventBadge(event: event) }
                else { Text("미실행").f(.caption).foregroundStyle(.secondary) }
                Image(systemName: "arrow.right").foregroundStyle(.secondary)
                Text("최종").f(.caption)
                EventBadge(event: decision.finalEvent ?? run.event)
            }
            if let summary = decision.summary, !summary.isEmpty {
                Text(summary).f(.callout).textSelection(.enabled)
            }
            ForEach(decision.reasons ?? []) { reason in
                VStack(alignment: .leading, spacing: 3) {
                    Text(reason.label).f(.caption, .semibold)
                    Text(reason.message).f(.callout).textSelection(.enabled)
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(12)
        .background(.blue.opacity(0.08), in: RoundedRectangle(cornerRadius: 8))
    }

    private func box(_ color: Color, _ title: String, _ body: String) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(title).f(.caption, .semibold).foregroundStyle(color)
            Text(body).f(.callout).textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(12)
        .background(color.opacity(0.08), in: RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(color.opacity(0.25)))
    }

    private func section(_ title: String, @ViewBuilder content: () -> some View) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            Text(title).f(.caption, .semibold).foregroundStyle(.secondary)
            content().frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private var meta: some View {
        VStack(alignment: .leading, spacing: 3) {
            Divider().padding(.vertical, 4)
            metaRow("시각", run.at ?? "-")
            metaRow("생성한 봇", run.botVersion ?? "버전 기록 없음")
            metaRow("계정", run.account ?? "-")
            metaRow("커밋", String((run.sha ?? "-").prefix(12)))
            if let d = run.reviewDecision { metaRow("PR 유효 판정", d.isEmpty ? "없음" : d) }
            if let p = run.postError { metaRow("게시 오류", p) }
            if let d = run.draft { metaRow("초안 파일", d) }
        }
    }

    private func metaRow(_ k: String, _ v: String) -> some View {
        HStack(alignment: .top, spacing: 8) {
            Text(k).f(.caption).foregroundStyle(.secondary).frame(width: 90, alignment: .leading)
            Text(v).f(.caption, mono: true).textSelection(.enabled)
        }
    }

    private func loadDraft() -> String? {
        guard let path = run.draft,
              let text = try? String(contentsOfFile: path, encoding: .utf8) else { return nil }
        return text
    }
}

private struct ReviewReportView: View {
    let reportEvent: String
    let rationale: String?
    let decision: DecisionRecord?
    let report: DraftReviewReport?
    let reviewBody: String?
    var recordedVerification: String?
    var repository: String?
    var revision: String?
    var openInline: ((String) -> Bool)?

    private var verification: String? {
        guard let body = reviewBody,
              let start = body.range(of: "\n### 검증 범위\n") else { return nil }
        let section = body[start.upperBound...].components(separatedBy: "\n### ").first ?? ""
        let trimmed = section.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
    }

    @ViewBuilder var body: some View {
        labeled("왜 \(eventLabel(reportEvent))인가") {
            Text(rationale ?? "저장된 판정 근거가 없습니다.")
                .f(.callout)
                .textSelection(.enabled)
        }
        if let report = report {
            if let change = report.change {
                labeled("변경 내용") { Text(change).textSelection(.enabled) }
            }
            if let intent = report.intent {
                labeled("작성자 의도") { Text(intent).textSelection(.enabled) }
            }
        }
        if let judgments = report?.judgments, !judgments.isEmpty {
            labeled("판정을 좌우한 근거") {
                ForEach(Array(judgments.enumerated()), id: \.offset) { _, judgment in
                    judgmentCard(judgment)
                }
            }
        }
        let reasons = (decision?.reasons ?? []).filter { $0.message != rationale }
        if !reasons.isEmpty {
            labeled("판정에 반영된 조건") {
                ForEach(reasons) { reason in
                    Label(reason.message, systemImage: "info.circle").textSelection(.enabled)
                }
            }
        }
        if decision?.judgeEvent == reportEvent, let report = report {
            if reportEvent == "COMMENT" {
                if let reason = report.whyNotApprove {
                    labeled("승인 보류 근거") { Text(reason).textSelection(.enabled) }
                }
                if let reason = report.whyNotRequestChanges {
                    labeled("코멘트로 남긴 이유") { Text(reason).textSelection(.enabled) }
                }
            }
            if let nextCheck = report.nextCheck {
                labeled("다음 판단에 필요한 것") { Text(nextCheck).textSelection(.enabled) }
            }
        }
        if let flow = report?.flow {
            labeled("관련 동작 흐름") {
                ReviewFlowDiagram(flow: flow)
            }
        }
        if let verification = verification ?? recordedVerification {
            let rows = verification.components(separatedBy: "\n").compactMap { line -> (String, String)? in
                guard line.hasPrefix("- "), let separator = line.range(of: ": **"),
                      line.hasSuffix("**") else { return nil }
                return (String(line.dropFirst(2)[..<separator.lowerBound]),
                        String(line[separator.upperBound...].dropLast(2)))
            }
            if !rows.isEmpty {
                labeled("검증 결과") {
                    Grid(alignment: .leading, horizontalSpacing: 16, verticalSpacing: 8) {
                        GridRow {
                            Text("확인 항목").fontWeight(.semibold)
                            Text("결과").fontWeight(.semibold)
                        }
                        Divider()
                        ForEach(Array(rows.prefix(6).enumerated()), id: \.offset) { _, row in
                            GridRow(alignment: .top) {
                                Markdown(text: row.0)
                                Markdown(text: row.1)
                            }
                        }
                    }
                }
            }
            DisclosureGroup("검증 세부 내역") { Markdown(text: verification) }
        }
        if let timing = report?.timing {
            labeled("실행 시간 비교") {
                Chart(Array(timing.points.enumerated()), id: \.offset) { _, point in
                    BarMark(x: .value("시간(초)", point.seconds), y: .value("확인 항목", point.name))
                        .accessibilityLabel(point.name)
                        .accessibilityValue("\(point.seconds)초")
                }
                .chartXAxisLabel("초")
                .frame(height: CGFloat(timing.points.count * 32 + 60))
                Text(timing.context).f(.callout).textSelection(.enabled)
            }
        }
    }

    private func judgmentCard(_ judgment: DraftReviewReport.Judgment) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(judgment.category).f(.caption, .semibold).foregroundStyle(.secondary)
            Text(judgment.title).f(.callout, .semibold).textSelection(.enabled)
            if let path = judgment.path, let repository, let revision {
                let location = judgment.line.map { "\(path):\($0)" } ?? path
                if let url = sourceURL(repository: repository, revision: revision, path: path, line: judgment.line) {
                    Button {
                        if openInline?(location) != true { NSWorkspace.shared.open(url) }
                    } label: {
                        Label(location, systemImage: "doc.text.magnifyingglass")
                    }
                    .buttonStyle(.link)
                }
            }
            labeled("관찰한 근거") { Text(judgment.observation).textSelection(.enabled) }
            labeled("판정에 미친 영향") { Text(judgment.impact).textSelection(.enabled) }
            if let resolution = judgment.resolution {
                labeled("판정을 다시 검토할 조건") { Text(resolution).textSelection(.enabled) }
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary.opacity(0.3), in: RoundedRectangle(cornerRadius: 8))
    }

    private func sourceURL(repository: String, revision: String, path: String, line: Int?) -> URL? {
        var components = URLComponents()
        components.scheme = "https"
        components.host = "github.com"
        components.path = "/\(repository)/blob/\(revision)/\(path)"
        components.fragment = line.map { "L\($0)" }
        return components.url
    }

    private func labeled(_ title: String, @ViewBuilder content: () -> some View) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            Text(title).f(.caption, .semibold).foregroundStyle(.secondary)
            content()
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

private struct ReviewFlowDiagram: View {
    let flow: DraftReviewReport.Flow

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            node(flow.start, emphasized: true)
            ForEach(Array((flow.steps ?? []).enumerated()), id: \.offset) { _, step in
                Image(systemName: "arrow.down")
                    .frame(width: 28, height: 24)
                    .foregroundStyle(.secondary)
                    .accessibilityHidden(true)
                node(step)
            }
            ForEach(Array(flow.branches.enumerated()), id: \.offset) { index, branch in
                HStack(alignment: .top, spacing: 6) {
                    GeometryReader { geometry in
                        let midY = min(18, geometry.size.height / 2)
                        Path { path in
                            path.move(to: CGPoint(x: 14, y: 0))
                            path.addLine(to: CGPoint(x: 14, y: index == flow.branches.count - 1 ? midY : geometry.size.height))
                            path.move(to: CGPoint(x: 14, y: midY))
                            path.addLine(to: CGPoint(x: 31, y: midY))
                            path.move(to: CGPoint(x: 27, y: midY - 4))
                            path.addLine(to: CGPoint(x: 31, y: midY))
                            path.addLine(to: CGPoint(x: 27, y: midY + 4))
                        }
                        .stroke(.secondary, lineWidth: 1)
                    }
                    .frame(width: 32)
                    .accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 5) {
                        Text(branch.label)
                            .f(.caption, .medium)
                            .foregroundStyle(.secondary)
                        node(branch.result)
                    }
                    .padding(.vertical, 6)
                }
                .fixedSize(horizontal: false, vertical: true)
            }
            Button {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(flow.mermaid, forType: .string)
            } label: {
                Label("Mermaid 코드 복사", systemImage: "doc.on.doc")
            }
            .buttonStyle(.link)
            .padding(.top, 8)
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary.opacity(0.3), in: RoundedRectangle(cornerRadius: 8))
        .textSelection(.enabled)
    }

    private func node(_ title: String, emphasized: Bool = false) -> some View {
        Text(title)
            .f(.callout, emphasized ? .semibold : .regular)
            .padding(.horizontal, 10)
            .padding(.vertical, 7)
            .background(emphasized ? Color.accentColor.opacity(0.14) : Color.secondary.opacity(0.1),
                        in: RoundedRectangle(cornerRadius: 6))
    }
}

// MARK: - 살아 있는 세션

struct LiveDetailView: View {
    @Environment(BotStore.self) private var store
    let session: LiveSession

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text(session.agent).f(.title2, .semibold)
                    Text(session.pr).f(.callout).foregroundStyle(.secondary)
                }
                if let c = store.current { subject(c) }
                HStack(spacing: 16) {
                    VStack(alignment: .leading) {
                        Text("턴").f(.caption2).foregroundStyle(.secondary)
                        Text(String(session.turns)).f(.title3, digits: true)
                    }
                    VStack(alignment: .leading) {
                        Text("마지막 활동").f(.caption2).foregroundStyle(.secondary)
                        Text("\(session.idleSeconds)초 전").f(.title3, digits: true)
                    }
                    if session.deniedTools > 0 {
                        VStack(alignment: .leading) {
                            Text("거절된 툴 호출").f(.caption2).foregroundStyle(.secondary)
                            Text("\(session.deniedTools)").f(.title3, digits: true)
                                .foregroundStyle(.orange)
                        }
                    }
                }
                VStack(alignment: .leading, spacing: 7) {
                    Text("툴 사용").f(.caption, .semibold).foregroundStyle(.secondary)
                    ForEach(session.tools.sorted(by: { $0.value > $1.value }), id: \.key) { name, n in
                        HStack {
                            Text(name).f(.callout, mono: true)
                            Spacer()
                            Text("\(n)").f(.callout, digits: true).foregroundStyle(.secondary)
                        }
                    }
                }
                if !session.lastDetail.isEmpty {
                    VStack(alignment: .leading, spacing: 5) {
                        Text("지금 보고 있는 것").f(.caption, .semibold)
                            .foregroundStyle(.secondary)
                        Text("\(session.lastTool) · \(session.lastDetail)")
                            .f(.callout, mono: true).textSelection(.enabled)
                    }
                }
                Text("세션 파일: \(session.id)")
                    .f(.caption2, mono: true).foregroundStyle(.tertiary).textSelection(.enabled)
            }
            .padding(20)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .defaultScrollAnchor(.top)
    }

    /// 지금 무엇을 보고 있는가 — 봇이 리뷰를 시작하며 남긴 state/current.json 에서 온다.
    /// 워크트리 경로에는 저장소와 번호밖에 없어서 작성자·요청자는 거기서만 나온다.
    @ViewBuilder
    private func subject(_ c: CurrentRun) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            if let t = c.title, !t.isEmpty {
                Text(t).f(.callout, .medium).lineLimit(2)
            }
            HStack(spacing: 14) {
                Label(c.author ?? "?", systemImage: "person")
                Label(c.requestedBy ?? "요청자 확인 안 됨", systemImage: "person.badge.plus")
                if let f = c.files, let ch = c.churn {
                    Label("파일 \(f) · \(ch)줄", systemImage: "doc.text")
                }
                if let sha = c.sha {
                    Label(String(sha.prefix(7)), systemImage: "number")
                }
            }
            .f(.caption).foregroundStyle(.secondary)
            if let coverage = c.coverage {
                Text("\(coverage.batches)묶음 · \(coverage.summary)")
                    .f(.caption, digits: true).foregroundStyle(.secondary)
            }
            HStack(spacing: 14) {
                if let started = c.started {
                    TimelineView(.periodic(from: .now, by: 1)) { _ in
                        let secs = max(0, Int(Date().timeIntervalSince(started)))
                        Label(String(format: "%d분 %02d초째", secs / 60, secs % 60),
                              systemImage: "timer").f(.caption, digits: true)
                    }
                }
                if let agents = c.agents, !agents.isEmpty {
                    Label(agents.joined(separator: " → "), systemImage: "person.2").f(.caption)
                }
                Spacer()
                if let url = c.url {
                    Button {
                        if let u = URL(string: url) { NSWorkspace.shared.open(u) }
                    } label: { Label("PR 열기", systemImage: "arrow.up.forward.square").f(.caption) }
                        .buttonStyle(.borderless)
                }
            }
            .foregroundStyle(.secondary)
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary.opacity(0.3), in: RoundedRectangle(cornerRadius: 8))
    }
}

// MARK: - 대기 중인 PR

struct PendingDetailView: View {
    @Environment(BotStore.self) private var store
    let pr: PendingPR
    @State private var confirming = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                VStack(alignment: .leading, spacing: 6) {
                    HStack(spacing: 10) {
                        PRNumberBadge(number: pr.number)
                        if pr.isDraft == true { DraftBadge(reason: pr.holdReason) }
                        Text(pr.repo).f(.callout).foregroundStyle(.secondary)
                    }
                    Text(pr.title).f(.callout).foregroundStyle(.secondary)
                    HStack(spacing: 10) {
                        Label(pr.prAuthor ?? pr.author, systemImage: "person")
                        if let n = pr.changedFiles { Label("파일 \(n)", systemImage: "doc") }
                        Label(shortTime(pr.updatedAt.replacingOccurrences(of: "Z", with: "")),
                              systemImage: "clock")
                        if pr.status == "new", let hold = pr.holdReason {
                            Label(statusText, systemImage: "pause.circle").foregroundStyle(.orange).help(hold)
                        } else {
                            Text(statusText).foregroundStyle(.orange)
                        }
                    }
                    .f(.caption).foregroundStyle(.secondary)
                }

                people
                if let insight = pr.insight { InsightDetailView(insight: insight) }

                HStack {
                    Button {
                        if let url = URL(string: pr.url) { NSWorkspace.shared.open(url) }
                    } label: { Label("GitHub 에서 열기", systemImage: "arrow.up.forward.square") }
                    Button {
                        confirming = true
                    } label: { Label(store.health == .running ? "재리뷰 예약" : "지금 재리뷰", systemImage: "sparkle.magnifyingglass") }
                        // 봇이 다른 PR 을 보는 중이어도 요청할 수 있다 — 대기열에 들어간다.
                        .disabled(store.draftLocked(pr.repo, pr.number) || !pr.watched)
                    QueueBadge(repo: pr.repo, number: pr.number)
                }
                .buttonStyle(.bordered)

                if let rec = store.reviewed["\(pr.repo)#\(pr.number)"] {
                    VStack(alignment: .leading, spacing: 3) {
                        Text("마지막 처리").f(.caption, .semibold).foregroundStyle(.secondary)
                        Text("\(rec.at ?? "-") · \(rec.event ?? "-") · 인라인 \(rec.inline ?? 0) · \(rec.event == "DISCARDED" ? "로컬 자료 정리됨" : rec.event == "PENDING" ? "검증 대기" : (rec.posted ?? false) ? "게시함" : "초안만")")
                            .f(.caption, mono: true)
                        Text("커밋 \(String((rec.sha ?? "-").prefix(12)))")
                            .f(.caption, mono: true).foregroundStyle(.secondary)
                    }
                }

                if !store.lastCommandOutput.isEmpty {
                    Text(store.lastCommandOutput)
                        .f(.caption, mono: true).textSelection(.enabled)
                        .padding(10)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(.quaternary.opacity(0.4), in: RoundedRectangle(cornerRadius: 6))
                }
            }
            .padding(20)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .confirmationDialog("이 PR 을 다시 리뷰할까요?", isPresented: $confirming) {
            Button("완료한 검토에 이어서 실행") {
                Task { await store.review(pr.repo, pr.number, mode: .resume) }
            }
            Button("근거를 유지하고 다시 판정 · 초안") {
                Task { await store.review(pr.repo, pr.number, mode: .reassess) }
            }
            Button("처음부터 전체 리뷰", role: .destructive) {
                Task { await store.review(pr.repo, pr.number, mode: .full) }
            }
            Button("취소", role: .cancel) {}
        } message: {
            Text("이어서 실행하면 같은 커밋에서 완료한 검토와 테스트를 재사용합니다. 다시 판정은 기존 초안을 새 판정으로 교체합니다. 나머지 두 방식은 게시 설정에 따라 GitHub에 올라갈 수 있습니다."
                 + (store.health == .running ? "\n\n봇이 다른 PR 을 보는 중이라 대기열에 들어가고, 하던 리뷰가 끝나면 이어서 시작합니다." : ""))
        }
    }

    /// 누가 나를 불렀고, 이 PR 이 어느 이슈에서 나왔는가.
    private var people: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                Image(systemName: "person.badge.plus").foregroundStyle(.secondary)
                Text("리뷰 요청").f(.caption).foregroundStyle(.secondary)
                Text(pr.requestedBy ?? "확인되지 않음")
                    .f(.callout, .medium)
                Text("→ 나").f(.caption).foregroundStyle(.tertiary)
            }
            if let issues = pr.issues, !issues.isEmpty {
                ForEach(issues) { issue in
                    HStack(alignment: .top, spacing: 8) {
                        Image(systemName: issue.state == "open"
                              ? "smallcircle.filled.circle" : "checkmark.circle")
                            .foregroundStyle(issue.state == "open" ? Color.green : .purple)
                        VStack(alignment: .leading, spacing: 2) {
                            HStack(spacing: 6) {
                                Text("#" + String(issue.number)).f(.callout, .medium)
                                Text(issue.title).f(.callout).lineLimit(2)
                            }
                            Text("발행 \(issue.author)").f(.caption).foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button {
                            if let url = URL(string: issue.url) { NSWorkspace.shared.open(url) }
                        } label: { Image(systemName: "arrow.up.forward.square") }
                            .buttonStyle(.borderless)
                    }
                }
            } else {
                Text("연결된 이슈를 찾지 못했습니다 (제목·본문의 #번호 를 따라갑니다)")
                    .f(.caption).foregroundStyle(.tertiary)
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary.opacity(0.3), in: RoundedRectangle(cornerRadius: 8))
    }

    private var statusText: String {
        if pr.status == "new", pr.holdReason != nil { return "자동 리뷰 보류" }
        return switch pr.status {
        case "posted": "리뷰 게시함"
        case "pending": "검증 대기"
        case "discarded": "로컬 자료 정리됨"
        case "draft": "초안만 있음 — 다음 틱에 재리뷰"
        case "new": "아직 리뷰 안 함"
        default: "감시 대상 아님"
        }
    }
}

/// 이 PR 이 대기열에 있으면 순번과 취소 버튼을 보인다.
struct QueueBadge: View {
    @Environment(BotStore.self) private var store
    let repo: String
    let number: Int

    var body: some View {
        if let position = store.queuePosition(repo, number) {
            HStack(spacing: 4) {
                Label("대기열 \(position)번째", systemImage: "list.number")
                    .f(.caption).foregroundStyle(.secondary)
                Button {
                    Task { await store.cancelQueued(repo, number) }
                } label: { Image(systemName: "xmark.circle") }
                    .buttonStyle(.borderless)
                    .help("대기열에서 뺍니다")
                    .disabled(store.busy != nil)
            }
        }
    }
}

// MARK: - 로그

struct LogPaneView: View {
    @Environment(BotStore.self) private var store
    @State private var showPicker = false

    /// 날짜 줄. 기본은 오늘만 보여 주고, 지난 날은 고를 때만 읽는다 — 로그를
    /// 한 파일에 쌓아 두면 어제 것이 오늘 것처럼 보인다.
    private var dayBar: some View {
        HStack(spacing: 8) {
            Text(store.logDay == BotPaths.today ? "오늘" : store.logDay)
                .f(.caption, .semibold)
            if store.logDay != BotPaths.today {
                Button("오늘로") { store.showLogDay(BotPaths.today) }.f(.caption2)
            }
            Spacer()
            let earlier = store.logDays.filter { $0 != store.logDay }
            if !earlier.isEmpty {
                Menu {
                    ForEach(earlier, id: \.self) { d in
                        Button(d == BotPaths.today ? "오늘" : d) { store.showLogDay(d) }
                    }
                } label: {
                    Label("지난 로그 \(earlier.count)일", systemImage: "calendar")
                        .f(.caption2)
                }
                .menuStyle(.borderlessButton).fixedSize()
            }
        }
        .padding(.horizontal, 16).padding(.vertical, 8)
        .background(.quaternary.opacity(0.25))
    }

    var body: some View {
        VStack(spacing: 0) {
        dayBar
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 2) {
                    ForEach(store.logLines) { line in
                        HStack(alignment: .top, spacing: 8) {
                            Text(line.time)
                                .f(.caption, digits: true).foregroundStyle(.tertiary)
                            Text(line.text)
                                .f(.caption, mono: true)
                                .foregroundStyle(line.isError ? Color.red : .primary)
                                .padding(.leading, line.indented ? 12 : 0)
                                .textSelection(.enabled)
                            Spacer(minLength: 0)
                        }
                        .id(line.id)
                    }
                }
                .padding(16)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .onChange(of: store.logLines.count) {
                if let last = store.logLines.last { proxy.scrollTo(last.id, anchor: .bottom) }
            }
            .onAppear {
                if let last = store.logLines.last { proxy.scrollTo(last.id, anchor: .bottom) }
            }
        }
        .overlay(alignment: .topTrailing) {
            if let err = store.statusError {
                Text(err).f(.caption).padding(8)
                    .background(.red.opacity(0.15), in: RoundedRectangle(cornerRadius: 6))
                    .padding(10)
            }
        }
        }
    }
}

// MARK: - 게시를 기다리는 초안

struct DraftDetailView: View {
    @Environment(BotStore.self) private var store
    let draft: DraftPayload
    @State private var confirming = false

    private enum Page: Hashable { case report, preview }
    @State private var page: Page = .report
    @State private var previewAnchor: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: 12) {
                head
                Picker("초안 보기", selection: $page) {
                    Text("검토 보고서").tag(Page.report)
                    Text("게시 미리보기").tag(Page.preview)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
            }
            .padding(20)
            Divider()
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: 16) {
                        if page == .report { reviewReport }
                        else { publishPreview }
                    }
                    .padding(20)
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .defaultScrollAnchor(.top)
                .onChange(of: previewAnchor) { _, anchor in
                    if let anchor { proxy.scrollTo(anchor, anchor: .top) }
                }
                .onChange(of: page) { _, selected in
                    if selected == .report { previewAnchor = nil }
                }
            }
            Divider()
            VStack(alignment: .leading, spacing: 8) {
                if let out = commandOutput { outputBox(out) }
                actions
            }
            .padding(12)
        }
        .confirmationDialog(publishQuestion, isPresented: $confirming) {
            Button(publishLabel, role: .destructive) { store.publish(draft) }
            Button("취소", role: .cancel) {}
        } message: {
            Text("\(publishConsequence)\n\n여기 보이는 그대로 \(draft.repo)#\(String(draft.number)) 에 올라갑니다. 리뷰를 다시 돌리지는 않습니다. 초안을 만든 뒤 새 커밋이 올라왔다면 게시가 실패하고, 다시 리뷰할지 묻습니다.")
        }
        // 게시가 새 커밋 때문에 실패했다 — 낡은 좌표로 올리지 않고 새 head 로 다시 리뷰할지 묻는다.
        .confirmationDialog("게시 실패 — 새 커밋이 올라왔습니다", isPresented: staleAsked) {
            Button("새 커밋으로 다시 리뷰") {
                store.stalePublishes.remove(publishKey)
                Task { await store.review(draft.repo, draft.number, mode: .resume) }
            }
            Button("나중에", role: .cancel) { store.stalePublishes.remove(publishKey) }
        } message: {
            Text("초안을 만든 뒤 \(draft.repo)#\(String(draft.number)) 에 새 커밋이 올라와 인라인 좌표가 어긋날 수 있어 게시하지 않았습니다.\n\n새 커밋 기준으로 다시 리뷰해 초안을 맞출까요? 게시 방식을 바꿔 두었다면 그 방식으로 방향을 정한 채 다시 리뷰합니다.")
        }
    }

    private var originalDecision: DecisionRecord? {
        draft.overridden?.decision ?? draft.decision
    }

    private var reportEvent: String {
        draft.overridden?.from ?? draft.effectiveEvent
    }

    @ViewBuilder private var reviewReport: some View {
        ReviewReportView(
            reportEvent: reportEvent,
            rationale: draft.overridden?.reason ?? originalDecision?.summary ?? draft.reason,
            decision: originalDecision, report: draft.report, reviewBody: draft.body,
            repository: draft.repo, revision: draft.sha,
            openInline: { location in
                guard draft.comments?.contains(where: { $0.id == location }) == true else { return false }
                previewAnchor = location
                page = .preview
                return true
            }
        )
        if let comments = draft.comments, !comments.isEmpty {
            labeled("관련 코드와 인라인 코멘트") {
                ForEach(comments) { comment in
                    Button {
                        previewAnchor = comment.id
                        page = .preview
                    } label: {
                        Label(comment.id, systemImage: "arrow.right")
                    }
                    .buttonStyle(.link)
                }
            }
        }
        if let dropped = draft.dropped, !dropped.isEmpty {
            DisclosureGroup("초안에서 제외한 지적 \(dropped.count)건") {
                ForEach(Array(dropped.enumerated()), id: \.offset) { _, finding in
                    Text("· [\(finding.severity ?? "?")] \(finding.title ?? "")")
                        .f(.caption).foregroundStyle(.secondary)
                }
            }
        }
    }

    @ViewBuilder private var publishPreview: some View {
        if let body = draft.body, !body.isEmpty {
            labeled("올라갈 요약 본문") {
                Markdown(text: body)
                    .padding(12)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(.quaternary.opacity(0.3), in: RoundedRectangle(cornerRadius: 8))
            }
        }
        if let comments = draft.comments, !comments.isEmpty {
            labeled("인라인 \(comments.count)건") {
                ForEach(comments) { comment in
                    VStack(alignment: .leading, spacing: 6) {
                        Text(comment.id).f(.caption, mono: true).foregroundStyle(.secondary)
                        if let hunk = comment.hunk, !hunk.isEmpty {
                            DiffHunkView(lines: hunk, focus: comment.line)
                        }
                        Markdown(text: comment.body)
                    }
                    .padding(10)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(.quaternary.opacity(0.3), in: RoundedRectangle(cornerRadius: 8))
                    .id(comment.id)
                }
            }
        }
    }

    private var head: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text(draft.label).f(.title2, .semibold)
                EventBadge(event: draft.event)
                Text("게시 대기").f(.caption2)
                    .padding(.horizontal, 6).padding(.vertical, 2)
                    .background(.orange.opacity(0.15), in: Capsule())
                    .foregroundStyle(.orange)
                if let from = draft.overridden?.from {
                    Text("사용자가 바꿈").f(.caption2)
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(.purple.opacity(0.15), in: Capsule())
                        .foregroundStyle(.purple)
                        .help("봇의 판정은 \(eventLabel(from)) 였습니다.")
                }
            }
            if let t = draft.title, !t.isEmpty {
                Text(t).f(.callout).foregroundStyle(.secondary)
            }
            HStack(spacing: 12) {
                Label(draft.requestedBy ?? "요청자 확인 안 됨", systemImage: "person.badge.plus")
                    .help("이 PR 의 리뷰를 나에게 요청한 사람")
                if let author = draft.author {
                    Label("\(author) 작성", systemImage: "person")
                }
            }
            .f(.caption).foregroundStyle(.secondary)
            Text("인라인 \(draft.inline ?? 0) · 본문 \(draft.demoted ?? 0) · \(draft.at ?? "-") · 커밋 \(String((draft.sha ?? "-").prefix(12)))")
                .f(.caption, mono: true).foregroundStyle(.secondary)
            Text("생성한 봇: \(draft.botVersion ?? "버전 기록 없음") · 현재 설치: \(store.installedBotVersion)")
                .f(.caption).foregroundStyle(.secondary)
            if let version = draft.botVersion, version != store.installedBotVersion {
                Text("현재 설치와 다른 버전에서 만든 초안입니다. 업데이트만으로 초안이 다시 생성되지는 않습니다.")
                    .f(.caption).foregroundStyle(.orange)
            }
        }
    }

    // 게시는 되돌릴 수 없고, 승인·변경요청은 사용자 이름으로 나가는 상태 변경이다.
    // 버튼과 확인 문구가 어느 쪽인지 분명히 말해야 한다.
    private var publishLabel: String {
        switch draft.event {
        case "APPROVE": "승인으로 게시"
        case "REQUEST_CHANGES": "변경 요청으로 게시"
        default: "코멘트로 게시"
        }
    }
    private var publishIcon: String {
        switch draft.event {
        case "APPROVE": "checkmark.seal.fill"
        case "REQUEST_CHANGES": "exclamationmark.octagon.fill"
        default: "paperplane.fill"
        }
    }
    private var publishQuestion: String {
        switch draft.event {
        case "APPROVE": "이 PR 을 승인(Approve)할까요?"
        case "REQUEST_CHANGES": "이 PR 에 변경 요청(Request changes)을 낼까요?"
        default: "이 초안을 코멘트로 올릴까요?"
        }
    }
    private var publishConsequence: String {
        switch draft.event {
        case "APPROVE":
            "✅ 승인입니다 — 내 이름의 Approve 로 기록되고, branch protection 의 required approval 을 채웁니다."
        case "REQUEST_CHANGES":
            "🛑 변경 요청입니다 — PR 이 차단 상태가 되고, 작성자가 반영한 뒤 직접 해제해야 머지됩니다."
        default:
            "💬 코멘트입니다 — 머지를 막지도, 승인하지도 않습니다."
        }
    }

    // 메뉴 항목 — "승인으로 바꾸기" 꼴. 봇의 판정으로 돌아가는 항목은 그렇다고 적는다.
    private func switchLabel(_ event: String) -> String {
        let to: String = switch event {
        case "APPROVE": "승인으로"
        case "REQUEST_CHANGES": "변경 요청으로"
        case "COMMENT": "코멘트로"
        default: "\(event) 로"
        }
        return event == draft.revertEvent ? "\(to) 되돌리기 (봇 판정)" : "\(to) 바꾸기"
    }
    private func switchIcon(_ event: String) -> String {
        if event == draft.revertEvent { return "arrow.uturn.backward" }
        return switch event {
        case "APPROVE": "checkmark.seal"
        case "REQUEST_CHANGES": "exclamationmark.octagon"
        default: "text.bubble"
        }
    }

    private var actions: some View {
        HStack {
            // 봇이 다른 PR 을 리뷰하는 중이어도 이 초안은 올릴 수 있다 — 게시는 이 PR
            // 만 잠근다. 같은 PR 을 리뷰 중일 때만 막는다.
            // 다른 초안이 게시되는 중이어도 누를 수 있다 — 대기열에 들어가 차례로 나간다.
            Button { confirming = true } label: {
                switch store.publishSlot(draft.repo, draft.number) {
                case .publishing: Label("게시 중…", systemImage: "arrow.up.circle")
                case .waiting(let position): Label("게시 대기 \(position)번째", systemImage: "clock")
                case nil: Label(publishLabel, systemImage: publishIcon)
                }
            }
            .buttonStyle(.borderedProminent)
            .disabled(store.publishBlocked(draft.repo, draft.number))
            .help(publishHelp)
            // 코멘트는 승인도 차단도 아니다 — 사람이 이어서 봐야 한다는 안내를 본문 맨
            // 위에 싣는다. 승인·변경 요청 초안에서는 꺼진 채 눌리지 않는다.
            Toggle(isOn: Binding(
                get: { draft.humanCheckOn },
                set: { on in Task { await store.setDraftHumanCheck(draft, on) } })) {
                Label("사람 확인", systemImage: "person.fill.checkmark")
            }
            .toggleStyle(.button)
            .controlSize(.small)
            .disabled(!draft.canMarkHumanCheck || store.draftLocked(draft.repo, draft.number))
            .help(draft.canMarkHumanCheck
                  ? (draft.humanCheckOn
                     ? "올라갈 본문 맨 위에 \"사람 확인 필요\" 안내가 들어 있습니다 — 다시 누르면 뺍니다"
                     : "올라갈 본문 맨 위에 \"사람 확인 필요\" 안내를 넣습니다. 게시 전까지 GitHub 에는 아무것도 올라가지 않습니다.")
                  : "코멘트로 게시할 때만 쓸 수 있습니다")
            if case .waiting = store.publishSlot(draft.repo, draft.number) {
                Button { store.cancelPublish(draft.repo, draft.number) } label: {
                    Label("대기 취소", systemImage: "xmark.circle")
                }
                .help("게시 대기열에서 뺍니다. 초안은 그대로 남습니다.")
            }

            Button {
                if let url = URL(string: "https://github.com/\(draft.repo)/pull/\(draft.number)") {
                    NSWorkspace.shared.open(url)
                }
            } label: { Label("PR 열기", systemImage: "arrow.up.forward.square") }

            Button {
                Task { await store.review(draft.repo, draft.number, mode: .resume) }
            } label: { Label(store.health == .running ? "다시 리뷰 예약" : "다시 리뷰", systemImage: "arrow.clockwise") }
                // 봇이 다른 PR 을 보는 중이어도 요청할 수 있다 — 대기열에 들어간다.
                .disabled(store.draftLocked(draft.repo, draft.number))
                .help(draft.overridden != nil
                      ? "바꿔 둔 게시 방식(\(eventLabel(draft.event ?? "COMMENT")))으로 방향을 정한 채 다시 리뷰합니다"
                      : "같은 변경이면 완료된 검토와 통과 결과를 재사용하고, 실패하거나 남은 검증을 다시 확인합니다")
            Button {
                Task { await store.review(draft.repo, draft.number, mode: .reassess) }
            } label: { Label("다시 판정", systemImage: "scale.3d") }
            .disabled(store.draftLocked(draft.repo, draft.number) || draft.overridden != nil)
            .help("기존 검토와 통과한 검증을 활용하고 결론은 새로 내려 초안을 교체합니다. 게시 방식 변경은 먼저 되돌려 주세요.")
            QueueBadge(repo: draft.repo, number: draft.number)

            // 읽어 보니 봇의 판정과 다르게 올리고 싶을 때 — 승인·코멘트·변경 요청 중
            // 지금 것을 뺀 나머지를 고른다. 파일만 바뀌고 올라가는 건 여전히 위의
            // 게시 버튼과 확인 창을 거친다. 사용자가 바꾼 초안이면 봇 판정으로
            // 돌아가는 항목이 따로 표시된다.
            Menu {
                ForEach(draft.switchableEvents, id: \.self) { event in
                    Button {
                        Task { await store.setDraftEvent(draft, event) }
                    } label: {
                        Label(switchLabel(event), systemImage: switchIcon(event))
                    }
                }
            } label: {
                Label("게시 방식 바꾸기", systemImage: "arrow.triangle.2.circlepath")
            }
            .help("초안을 어떤 리뷰 이벤트로 게시할지 바꿉니다. 게시 전까지 GitHub 에는 아무것도 올라가지 않습니다.")
            .disabled(store.draftLocked(draft.repo, draft.number))

            if store.busy != nil { ProgressView().controlSize(.small) }
        }
        .buttonStyle(.bordered)
    }

    private var staleAsked: Binding<Bool> {
        Binding(
            get: { store.stalePublishes.contains(publishKey) },
            set: { if !$0 { store.stalePublishes.remove(publishKey) } })
    }

    private var publishHelp: String {
        switch store.publishSlot(draft.repo, draft.number) {
        case .publishing: return "GitHub 에 올리는 중입니다"
        case .waiting: return "앞선 게시가 끝나면 이어서 올립니다"
        case nil:
            if reviewingThisPR { return "봇이 이 PR 을 리뷰하는 중입니다 — 끝나면 게시할 수 있습니다" }
            return store.busy != nil ? "다른 작업이 끝나면 이어서 올립니다 — 지금 눌러 두면 게시 대기열에 들어갑니다" : ""
        }
    }

    private var publishKey: String { PublishQueue.key(draft.repo, draft.number) }

    private var reviewingThisPR: Bool {
        store.health == .running && store.current?.repo == draft.repo && store.current?.number == draft.number
    }

    /// 게시가 거절되면 그 이유가 여기로 온다 — 새 커밋이 올라온 경우가 대표적이다.
    private var commandOutput: String? {
        let out = store.lastCommandOutput
        return out.isEmpty ? nil : out
    }

    private func outputBox(_ text: String) -> some View {
        Text(text)
            .f(.caption, mono: true).textSelection(.enabled)
            .padding(10)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(text.contains("게시하지 않습니다") || text.contains("실패")
                        ? Color.red.opacity(0.1) : Color.green.opacity(0.1),
                        in: RoundedRectangle(cornerRadius: 6))
    }

    private func labeled(_ title: String, @ViewBuilder content: () -> some View) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            Text(title).f(.caption, .semibold).foregroundStyle(.secondary)
            content().frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}
