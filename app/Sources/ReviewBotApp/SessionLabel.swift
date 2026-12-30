import Foundation

/// 봇이 적은 작업 ID 를 사람이 읽는 이름으로 바꾼다.
enum SessionLabel {
    static func task(_ value: String) -> String? {
        if value.hasPrefix("batch-") {
            let parts = value.split(separator: "-", maxSplits: 2)
            if parts.count == 3, let number = Int(parts[1]), number > 0, validName(String(parts[2])) {
                return "\(parts[2]) · 묶음 \(number)"
            }
        }
        if value.hasPrefix("integration-") {
            let name = String(value.dropFirst("integration-".count))
            if validName(name) { return "\(name) · 통합 검토" }
        }
        if value.hasPrefix("verify-"), let number = Int(value.dropFirst("verify-".count)), number >= 0 {
            return "반증 검토 \(number + 1)"
        }
        if value == "verdict" { return "최종 판정" }
        if value == "polish" || value.hasPrefix("polish-") { return "문장 다듬기" }
        return validName(value) ? value : nil
    }

    private static func validName(_ value: String) -> Bool {
        !value.isEmpty && value.range(of: "^[A-Za-z0-9_-]+$", options: .regularExpression) != nil
    }
}
