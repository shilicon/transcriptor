import Foundation

@main
struct DecodeContractProbe {
    static func main() throws {
        let folder = URL(fileURLWithPath: CommandLine.arguments[1])
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let summaries = try decoder.decode([JobSummary].self, from: Data(contentsOf: folder.appendingPathComponent("list.json")))
        var observations: [[String: Any]] = []
        for summary in summaries {
            var row: [String: Any] = ["id": summary.id, "summary_corrupt": summary.corrupt ?? false]
            do {
                _ = try decoder.decode(Job.self, from: Data(contentsOf: folder.appendingPathComponent("\(summary.id).json")))
                row["detail_decode"] = "accepted"
                precondition(summary.id == "healthy", "Damaged detail unexpectedly decoded")
            } catch {
                row["detail_decode"] = "rejected"
                row["error"] = String(describing: error)
                precondition(summary.id != "healthy", "Healthy detail should decode")
            }
            observations.append(row)
        }
        let output = try JSONSerialization.data(withJSONObject: ["accepted_summaries": summaries.count, "details": observations], options: [.prettyPrinted, .sortedKeys])
        print(String(decoding: output, as: UTF8.self))
    }
}
