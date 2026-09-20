import Foundation

/// Talks to the menu's helper (`hearth serve --background`), which does everything that acts:
/// runs a card, dismisses one, starts a run, switches the nightly job back on. It is found
/// through dashboard.json and started with `launchctl kickstart` when it isn't answering. The
/// helper is believed only if its process is alive, is yours, started before it wrote the file,
/// and answers a ping with that same pid: a file left behind by a helper that died doesn't make
/// whatever now listens on its port "the helper". Only ever 127.0.0.1 (DashboardInfo checks
/// that), the token in a header, no redirects, no cache, no cookies, no proxies, one request
/// at a time.
final class DashboardClient: NSObject, URLSessionTaskDelegate {
    static let startWait = 10.0

    private let paths: Paths
    private var session: URLSession!
    private let queue = DispatchQueue(label: "ai.hearth.menubar.helper")

    init(paths: Paths) {
        self.paths = paths
        super.init()
        let setup = URLSessionConfiguration.ephemeral
        setup.connectionProxyDictionary = [:]
        setup.requestCachePolicy = .reloadIgnoringLocalCacheData
        setup.urlCache = nil
        setup.httpCookieStorage = nil
        setup.httpShouldSetCookies = false
        setup.httpCookieAcceptPolicy = .never
        setup.waitsForConnectivity = false
        setup.timeoutIntervalForResource = 90
        session = URLSession(configuration: setup, delegate: self, delegateQueue: nil)
    }

    /// Never follow a redirect: the token would go along with it.
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    /// Send one request, starting the helper first if it isn't answering. `done` runs on the
    /// main thread.
    func send(_ request: HelperRequest, done: @escaping @MainActor (HelperResult) -> Void) {
        queue.async {
            let result: HelperResult
            if let helper = self.ready() {
                switch self.exchange(request, helper) {
                case .answer(let response): result = .answered(response)
                case .notSent: result = .helperDown
                case .lost: result = .noAnswer
                }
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
              Liveness.processRuns(pid: helper.pid, since: helper.startedAt),
              case .answer(let pong) = exchange(.ping, helper), helper.answers(pong)
        else { return nil }
        return helper
    }

    private enum Outcome {
        case answer(HelperResponse)
        case notSent        // nothing there to connect to
        case lost           // sent, and then no answer
    }

    private func exchange(_ request: HelperRequest, _ helper: DashboardInfo) -> Outcome {
        guard let url = helper.url(request) else { return .notSent }
        var call = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData,
                              timeoutInterval: request.timeout)
        call.httpMethod = request.method
        call.setValue(helper.token, forHTTPHeaderField: "x-hearth-token")
        let finished = DispatchSemaphore(value: 0)
        var outcome = Outcome.lost
        let task = session.dataTask(with: call) { data, response, error in
            if let http = response as? HTTPURLResponse, http.url?.host == DashboardInfo.host,
               http.url?.port == helper.port {
                outcome = .answer(HelperResponse(status: http.statusCode, body: data))
            } else if let error = error as? URLError,
                      [.cannotConnectToHost, .cannotFindHost, .badURL].contains(error.code) {
                outcome = .notSent
            }
            finished.signal()
        }
        task.resume()
        if finished.wait(timeout: .now() + request.timeout + 5) == .timedOut {
            task.cancel()
            return .lost
        }
        return outcome
    }
}
