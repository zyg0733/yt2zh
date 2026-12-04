import SwiftUI

// This target satisfies Xcode's UI-test runner requirements. The tests
// explicitly launch the separately installed Release application by URL.
@main
struct VerificationHost: App {
    var body: some Scene { WindowGroup { EmptyView() } }
}
