import Foundation

/// Talks to the menu's helper (`hearth serve --background`), which does everything that acts:
/// runs a card, dismisses one, starts a run, switches the nightly job back on. It is found
/// through dashboard.json and started with `launchctl kickstart` when it isn't answering. Only
/// ever 127.0.0.1 (DashboardInfo checks that), the token in a header, no cache, no cookies, no
/// proxies, one request at a time.
final class DashboardClient {
    static let startWait = 10.0

    private let paths: Paths
    private let session: URLSession
    private let queue = DispatchQueue(label: "ai.hearth.menubar.helper")

    init(paths: Paths) {
        self.paths = paths
        let setup = URLSessionConfiguration.ephemeral
        setup.connectionProxyDictionary = [:]
        setup.requestCachePolicy = .reloadIgnoringLocalCacheData
        setup.urlCache = nil
        setup.httpCookieStorage = nil
        setup.httpShouldSetCookies = false
        setup.httpCookieAcceptPolicy = .never
        setup.waitsForConnectivity = false
        setup.timeoutIntervalForResource = 90
        session = URLSession(configuration: setup)
    }

    /// Send one request, starting the helper first if it isn't answering. `done` runs on the
    /// main thread.
    func send(_ request: HelperRequest, done: @escaping @MainActor (HelperResult) -> Void) {
        queue.async {
            let result: HelperResult
            if let helper = self.ready(), let response = self.exchange(request, helper) {
                result = .answered(response)
            } else {
                result = .helperDown
            }
            DispatchQueue.main.async { MainActor.assumeIsolated { done(result) } }
        }
    }

    /// The helper's address once it answers, for Open dashboard. `done` runs on the main thread.
    func dashboard(done: @escaping @MainActor (DashboardInfo?) -> Void) {
        queue.async {
            let helper = self.ready()
            DispatchQueue.main.async { MainActor.assumeIsolated { done(helper) } }
        }
    }

    /// The helper, answering; started if it wasn't. Waits up to ten seconds.
    private func ready() -> DashboardInfo? {
        if let helper = answering() { return helper }
        _ = Launchctl.startHelper()
        let deadline = Date().addingTimeInterval(DashboardClient.startWait)
        while Date() < deadline {
            Thread.sleep(forTimeInterval: 0.25)
            if let helper = answering() { return helper }
        }
        return nil
    }

    private func answering() -> DashboardInfo? {
        guard let helper = DashboardInfo.read(paths.helperFile),
              let pong = exchange(.ping, helper), pong.ok else { return nil }
        return helper
    }

    /// One request and its answer; nil when the helper couldn't be reached.
    private func exchange(_ request: HelperRequest, _ helper: DashboardInfo) -> HelperResponse? {
        guard let url = helper.url(request) else { return nil }
        var call = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData,
                              timeoutInterval: request.timeout)
        call.httpMethod = request.method
        call.setValue(helper.token, forHTTPHeaderField: "x-hearth-token")
        let finished = DispatchSemaphore(value: 0)
        var answer: HelperResponse?
        let task = session.dataTask(with: call) { data, response, _ in
            if let http = response as? HTTPURLResponse {
                answer = HelperResponse(status: http.statusCode, body: data)
            }
            finished.signal()
        }
        task.resume()
        if finished.wait(timeout: .now() + request.timeout + 5) == .timedOut {
            task.cancel()
            return nil
        }
        return answer
    }
}
