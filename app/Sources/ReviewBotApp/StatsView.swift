import SwiftUI

/// state/usage.jsonl 한 줄 — 리뷰 요청 한 건, PR 을 한 번 처리하며 쓴 비용, 게시한 판정 한 건 중 하나다.
/// 장부에는 토큰 수도 있지만 화면은 비용만 쓴다.
struct UsageEntry: Decodable, Sendable {
    var kind: String
    var at: String
    var by: String?
    var author: String?
    var event: String?
    var costUSD: Double?

    enum CodingKeys: String, CodingKey {
        case kind, at, by, author, event
        case costUSD = "cost_usd"
    }
}

enum UsageWindow: String, CaseIterable, Sendable {
    case day, week, month

    var label: String {
        switch self {
        case .day: "최근 1일"
        case .week: "최근 1주"
        case .month: "최근 1달"
        }
    }
    var seconds: TimeInterval {
        switch self {
        case .day: 86_400
        case .week: 7 * 86_400
        case .month: 30 * 86_400
        }
    }
}

struct UsageRow: Identifiable, Equatable, Sendable {
    var user: String
    var requests = 0
    var reviews = 0
    var cost = 0.0
    var changes = 0
    var comments = 0
    var approvals = 0

    var id: String { user.lowercased() }
    var verdicts: Int { changes + comments + approvals }
    /// 판정 가운데 변경 요청이 차지하는 몫. 판정이 없으면 정렬에서 맨 아래로 가게 -1 이다.
    var changeShare: Double { verdicts > 0 ? Double(changes) / Double(verdicts) : -1 }

    func percent(_ part: Int) -> Int {
        verdicts > 0 ? Int((Double(part) / Double(verdicts) * 100).rounded()) : 0
    }

    fileprivate mutating func add(_ entry: UsageEntry) {
        switch (entry.kind, entry.event) {
        case ("request", _): requests += 1
        case ("review", _): reviews += 1; cost += entry.costUSD ?? 0
        case ("verdict", "REQUEST_CHANGES"): changes += 1
        case ("verdict", "COMMENT"): comments += 1
        case ("verdict", "APPROVE"): approvals += 1
        default: break
        }
    }
}

/// 창 안의 장부를 요청한 사람별로 접은 것. 요청자를 모르는 줄은 봇이 이미 작성자로 채워 둔다.
struct UsageReport: Sendable {
    static let unknown = "알 수 없음"
    var rows: [UsageRow]
    var total: UsageRow

    init(_ entries: [UsageEntry], window: UsageWindow, now: Date) {
        let parser = ISO8601DateFormatter()
        let from = now.addingTimeInterval(-window.seconds)
        var byUser: [String: UsageRow] = [:]
        var total = UsageRow(user: "")
        for entry in entries where ["request", "review", "verdict"].contains(entry.kind) {
            guard let at = parser.date(from: entry.at), at > from, at <= now else { continue }
            let name = [entry.by, entry.author].compactMap { $0 }.first { !$0.isEmpty } ?? Self.unknown
            // GitHub 로그인은 대소문자를 가리지 않는다.
            byUser[name.lowercased(), default: UsageRow(user: name)].add(entry)
            total.add(entry)
        }
        rows = byUser.values.sorted {
            ($0.requests, $0.verdicts, $1.user.lowercased()) > ($1.requests, $1.verdicts, $0.user.lowercased())
        }
        self.total = total
    }
}

struct StatsPaneView: View {
    @Environment(BotStore.self) private var store
    @AppStorage("usage.window") private var window: UsageWindow = .month
    @State private var order = [KeyPathComparator(\UsageRow.requests, order: .reverse)]

    var body: some View {
        // 창의 끝이 "지금" 이라 열어 둔 채로도 오래된 줄이 빠져나가게 주기적으로 다시 접는다.
        TimelineView(.periodic(from: .now, by: 60)) { context in
            content(UsageReport(store.usage, window: window, now: context.date))
        }
        .padding(20)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private func content(_ report: UsageReport) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("통계").f(.title2, .semibold)
            Text("나에게 리뷰를 요청한 사람별로, 요청 횟수와 내가 낸 판정의 비율, 그 리뷰에 봇이 쓴 비용(USD)을 보여 줍니다.")
                .f(.caption).foregroundStyle(.secondary)
            Picker("기간", selection: $window) {
                ForEach(UsageWindow.allCases, id: \.self) { Text($0.label).tag($0) }
            }
            .pickerStyle(.segmented).labelsHidden().frame(maxWidth: 320)

            HStack(spacing: 10) {
                tile("리뷰 요청", "\(report.total.requests)건")
                tile("게시한 판정", "\(report.total.verdicts)건")
                tile("비용", cost(report.total.cost))
                    .help("봇이 리뷰를 \(report.total.reviews)회 돌리며 쓴 비용입니다. 실패한 리뷰도 포함합니다.")
            }
            if report.total.verdicts > 0 {
                HStack(spacing: 12) {
                    ratio(report.total).frame(maxWidth: 260)
                    legend("변경 요청", report.total.changes, report.total, .red)
                    legend("코멘트", report.total.comments, report.total, .blue)
                    legend("승인", report.total.approvals, report.total, .green)
                }
            }

            if report.rows.isEmpty {
                ContentUnavailableView {
                    Label("\(window.label) 동안 기록이 없습니다", systemImage: "chart.bar")
                } description: {
                    Text("리뷰 요청이 들어오거나 리뷰를 게시하면 여기에 쌓입니다.")
                }
            } else {
                Table(report.rows.sorted(using: order), sortOrder: $order) {
                    TableColumn("사용자", value: \.user) { Text($0.user).f(.callout, .medium) }
                    TableColumn("요청", value: \.requests) { number("\($0.requests)") }.width(44)
                    TableColumn("변경 요청", value: \.changes) { count($0.changes, $0) }.width(76)
                    TableColumn("코멘트", value: \.comments) { count($0.comments, $0) }.width(76)
                    TableColumn("승인", value: \.approvals) { count($0.approvals, $0) }.width(76)
                    TableColumn("비율", value: \.changeShare) { ratio($0) }.width(min: 70, ideal: 110)
                    TableColumn("비용", value: \.cost) { number(cost($0.cost)) }.width(64)
                }
                Text("판정은 GitHub 에 게시된 것만 셉니다 — 초안으로 남은 리뷰와 스레드 답글은 빠집니다. 비용은 이 기능이 들어간 뒤의 리뷰부터 쌓이고, 요청자를 알 수 없는 PR 은 작성자 몫으로 셉니다.")
                    .f(.caption).foregroundStyle(.secondary)
            }
        }
    }

    private func tile(_ title: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title).f(.caption).foregroundStyle(.secondary)
            Text(value).f(.title3, .semibold, digits: true)
        }
        .frame(maxWidth: 170, alignment: .leading)
        .padding(.horizontal, 12).padding(.vertical, 10)
        .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 8))
        .accessibilityElement(children: .combine)
    }

    private func legend(_ title: String, _ part: Int, _ row: UsageRow, _ color: Color) -> some View {
        HStack(spacing: 5) {
            Circle().fill(color).frame(width: 8, height: 8)
            Text("\(title) \(part)건 · \(row.percent(part))%").f(.caption, digits: true)
        }
        .accessibilityElement(children: .combine)
    }

    private func number(_ text: String) -> some View {
        Text(text).f(.callout, digits: true).frame(maxWidth: .infinity, alignment: .trailing)
    }

    private func count(_ part: Int, _ row: UsageRow) -> some View {
        number(row.verdicts > 0 ? "\(part) · \(row.percent(part))%" : "–")
            .foregroundStyle(part > 0 ? .primary : .secondary)
    }

    /// 변경 요청·코멘트·승인의 몫을 한 줄 막대로. 색은 판정 배지와 같다.
    private func ratio(_ row: UsageRow) -> some View {
        GeometryReader { geo in
            HStack(spacing: 1) {
                ForEach([(row.changes, Color.red), (row.comments, .blue), (row.approvals, .green)], id: \.1) { part, color in
                    if part > 0 {
                        Rectangle().fill(color.opacity(0.75))
                            .frame(width: max(2, (geo.size.width - 2) * CGFloat(part) / CGFloat(row.verdicts)))
                    }
                }
            }
            .clipShape(RoundedRectangle(cornerRadius: 3))
            .frame(maxHeight: .infinity, alignment: .center)
        }
        .frame(height: 9)
        .help(row.verdicts > 0
              ? "변경 요청 \(row.percent(row.changes))% · 코멘트 \(row.percent(row.comments))% · 승인 \(row.percent(row.approvals))%"
              : "게시한 판정이 없습니다")
        .accessibilityHidden(true)
    }

    private func cost(_ usd: Double) -> String { String(format: "$%.2f", usd) }
}
