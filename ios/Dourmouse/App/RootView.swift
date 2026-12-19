import SwiftUI
import DourmouseKit

struct RootView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        switch model.phase {
        case .starting:
            ProgressView()
        case .unpaired:
            PairView()
        case .locked:
            LockView()
        case .ready:
            MainTabs()
        }
    }
}

struct MainTabs: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        TabView {
            ChatView()
                .tabItem { Label("Chat", systemImage: "bubble.left.and.bubble.right") }
            ApprovalsView()
                .tabItem { Label("Approvals", systemImage: "checkmark.seal") }
                .badge(model.conversation.pending.count)
            TodayView()
                .tabItem { Label("Today", systemImage: "sun.max") }
            PhoneView()
                .tabItem { Label("iPhone", systemImage: "iphone") }
        }
    }
}

struct LockView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        VStack(spacing: 20) {
            Spacer()
            Image(systemName: "lock.fill").font(.system(size: 44)).foregroundStyle(.secondary)
            Text("Dourmouse").font(.title.weight(.semibold))
            if let message = model.lockMessage { Text(message).font(.footnote).foregroundStyle(.secondary) }
            Spacer()
            Button {
                Task { await model.unlock() }
            } label: {
                Label("Unlock", systemImage: "faceid").frame(maxWidth: .infinity, minHeight: 28)
            }
            .buttonStyle(.borderedProminent)
            .buttonBorderShape(.roundedRectangle(radius: 12))
            .controlSize(.large)
        }
        .padding(24)
    }
}
