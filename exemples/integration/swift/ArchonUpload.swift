// ARCHON depuis Swift (iOS 15+, macOS 12+) : envoi avec progression, suivi de la tâche, lecture AVPlayer.
//
// Le jeton (atk_...) vient de VOTRE backend (route /api/archon-token) : jamais de clé d'API dans l'app.
import AVKit
import Foundation

struct ArchonJob: Decodable {
    let id: String
    let status: String
    let progress: Double?
    let result: ArchonFile?
}

struct ArchonFile: Decodable {
    let name: String
    let size: Int
    let stored_size: Int
}

final class Archon: NSObject, URLSessionTaskDelegate {
    let server: URL
    var token: String
    var onProgress: ((Double) -> Void)?

    init(server: URL, token: String) {
        self.server = server
        self.token = token
    }

    static func fetchToken(from backend: URL) async throws -> String {
        let (data, _) = try await URLSession.shared.data(from: backend)
        return String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func request(_ path: String, method: String = "GET") -> URLRequest {
        var request = URLRequest(url: URL(string: path, relativeTo: server)!)
        request.httpMethod = method
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        return request
    }

    /// Envoie un fichier (compression en arrière-plan par le service) et attend qu'il soit stocké.
    func upload(file: URL, name: String) async throws -> ArchonFile {
        let encoded = name.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed.subtracting(CharacterSet(charactersIn: "/")))!
        var put = request("v1/files/\(encoded)?background=1", method: "PUT")
        put.setValue("respond-async", forHTTPHeaderField: "Prefer")
        let (data, response) = try await URLSession.shared.upload(for: put, fromFile: file, delegate: self)
        let status = (response as! HTTPURLResponse).statusCode
        guard (200..<300).contains(status) else { throw URLError(.badServerResponse) }
        if status != 202 { return try JSONDecoder().decode(ArchonFile.self, from: data) }
        var job = try JSONDecoder().decode(ArchonJob.self, from: data)
        while true {
            try await Task.sleep(nanoseconds: 500_000_000)
            let (data, _) = try await URLSession.shared.data(for: request("v1/jobs/\(job.id)"))
            job = try JSONDecoder().decode(ArchonJob.self, from: data)
            if job.status == "done", let file = job.result { return file }
            if job.status == "failed" || job.status == "cancelled" { throw URLError(.cannotWriteToFile) }
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didSendBodyData bytesSent: Int64,
                    totalBytesSent: Int64, totalBytesExpectedToSend: Int64) {
        onProgress?(Double(totalBytesSent) / Double(max(totalBytesExpectedToSend, 1)))
    }

    /// URL lisible par AVPlayer (plages HTTP : avance rapide) : le jeton passe en paramètre ?token=.
    func playerURL(name: String) -> URL {
        var components = URLComponents(url: server.appendingPathComponent("v1/files/\(name)"),
                                       resolvingAgainstBaseURL: false)!
        components.queryItems = [URLQueryItem(name: "token", value: token)]
        return components.url!
    }
}

// SwiftUI :
//   let archon = Archon(server: URL(string: "https://archon.example.com/")!,
//                       token: try await Archon.fetchToken(from: URL(string: "https://app.example.com/api/archon-token")!))
//   let stored = try await archon.upload(file: pickedURL, name: "user-42-\(pickedURL.lastPathComponent)")
//   VideoPlayer(player: AVPlayer(url: archon.playerURL(name: stored.name)))
