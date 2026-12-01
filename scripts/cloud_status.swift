import Foundation

let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
let keys: Set<URLResourceKey> = [.isRegularFileKey, .isUbiquitousItemKey, .ubiquitousItemIsUploadedKey]
var files = 0
var uploaded = 0
var unknown = 0
if let enumerator = FileManager.default.enumerator(at: root, includingPropertiesForKeys: Array(keys)) {
    for case let url as URL in enumerator {
        if url.pathComponents.contains("locks") || url.lastPathComponent == ".DS_Store" { continue }
        do {
            let values = try url.resourceValues(forKeys: keys)
            if values.isRegularFile != true { continue }
            files += 1
            if values.isUbiquitousItem == true && values.ubiquitousItemIsUploaded == true {
                uploaded += 1
            } else if values.ubiquitousItemIsUploaded == nil {
                unknown += 1
            }
        } catch { unknown += 1 }
    }
}
let result: [String: Any] = ["files": files, "uploaded": uploaded, "unknown": unknown,
                           "client_upload_confirmed": files > 0 && uploaded == files]
let data = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
print(String(data: data, encoding: .utf8)!)
