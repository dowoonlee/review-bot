import SwiftUI

struct ReviewHours: Equatable {
    static let weekdays = ["월", "화", "수", "목", "금", "토", "일"]
    var start = "22:00"
    var end = "07:00"
    var days = Set(1...7)

    static func read(_ value: Any?) -> ReviewHours? {
        guard let value, !(value is NSNull) else { return nil }
        let fields = value as? [String: Any] ?? [:]
        return ReviewHours(start: fields["start"] as? String ?? "", end: fields["end"] as? String ?? "",
                           days: Set(fields["days"] == nil ? Array(1...7) : fields["days"] as? [Int] ?? []))
    }

    var valid: Bool {
        let pattern = #/^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/#
        return start != end && start.wholeMatch(of: pattern) != nil && end.wholeMatch(of: pattern) != nil
            && !days.isEmpty && days.isSubset(of: Set(1...7))
    }

    var label: String {
        guard valid else { return "시간 설정 확인 필요" }
        let names = days.count == 7 ? "매일" : days.sorted().map { Self.weekdays[$0 - 1] }.joined(separator: "·")
        return "\(names) \(start) ~ \(start > end ? "다음 날 " : "")\(end)"
    }

    var arguments: [String] {
        ["hours", "\(start)-\(end)", "--days", days.sorted().map(String.init).joined(separator: ",")]
    }

    func allows(_ date: Date, calendar: Calendar = .current) -> Bool {
        guard valid else { return false }
        let parts = calendar.dateComponents([.weekday, .hour, .minute], from: date)
        let clock = String(format: "%02d:%02d", parts.hour!, parts.minute!)
        var day = (parts.weekday! + 5) % 7 + 1
        if start > end && clock < end { day = day == 1 ? 7 : day - 1 }
        return days.contains(day) && (start < end ? start <= clock && clock < end : clock >= start || clock < end)
    }
}

struct ReviewHoursEditor: View {
    let saved: ReviewHours?
    let busy: Bool
    let apply: (ReviewHours?) -> Void
    @State private var enabled: Bool
    @State private var window: ReviewHours

    init(saved: ReviewHours?, busy: Bool, apply: @escaping (ReviewHours?) -> Void) {
        self.saved = saved
        self.busy = busy
        self.apply = apply
        _enabled = State(initialValue: saved != nil)
        _window = State(initialValue: saved ?? ReviewHours())
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Toggle("작업 시간 제한", isOn: $enabled).toggleStyle(.switch)
                Spacer()
                Button("적용") { apply(enabled ? window : nil) }
                    .buttonStyle(.borderedProminent)
                    .disabled(enabled ? (!window.valid || saved == window) : saved == nil)
            }
            if enabled {
                HStack(spacing: 6) {
                    Text("시작 요일")
                    ForEach(1...7, id: \.self) { day in
                        Toggle(ReviewHours.weekdays[day - 1], isOn: Binding(
                            get: { window.days.contains(day) },
                            set: { if $0 { window.days.insert(day) } else { window.days.remove(day) } }
                        )).toggleStyle(.button)
                    }
                }
                HStack {
                    Text("시작")
                    TextField("22:00", text: $window.start).accessibilityLabel("시작 시각").frame(width: 64)
                    Text(window.start > window.end ? "~ 다음 날 종료" : "~ 종료")
                    TextField("07:00", text: $window.end).accessibilityLabel("종료 시각").frame(width: 64)
                    Text("Mac 현지 시각 · 24시간제").font(.caption).foregroundStyle(.secondary)
                }.textFieldStyle(.roundedBorder).monospacedDigit()
                if !window.valid {
                    Text("요일을 선택하고 서로 다른 시작·종료 시각을 HH:MM으로 입력하세요.")
                        .foregroundStyle(.orange).font(.caption)
                }
            }
            Text("현재 적용: \(saved?.label ?? "시간 제한 없음")").font(.callout).monospacedDigit()
            Text("허용 시간의 첫 틱부터 새 리뷰를 시작합니다. 진행 중인 PR은 끝까지 처리하며 직접 요청한 리뷰는 시간과 관계없이 실행합니다.")
                .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
        .disabled(busy)
        .onChange(of: saved) { _, new in
            enabled = new != nil
            if let new { window = new }
        }
    }
}
