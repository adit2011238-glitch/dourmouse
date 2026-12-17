import SwiftUI
import DourmouseKit

@main
struct DourmouseApp: App {
    @State private var model = AppModel()
    @Environment(\.scenePhase) private var scenePhase

    var body: some Scene {
        WindowGroup {
            RootView()
                .environment(model)
                .task { await model.start() }
                .onChange(of: scenePhase) { _, phase in model.sceneChanged(to: phase) }
                .onOpenURL { model.handle(url: $0) }
        }
    }
}
