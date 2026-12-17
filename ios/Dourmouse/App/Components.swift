import SwiftUI

/// The big red button, on every screen. One tap sends the stop; there is no confirmation to get past.
struct StopButton: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        Button {
            Task { await model.stopEverything() }
        } label: {
            Text("Stop everything")
                .font(.title3.weight(.bold))
                .frame(maxWidth: .infinity, minHeight: 56)
                .foregroundStyle(.white)
                .background(Color.red, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        }
        .buttonStyle(.plain)
        .sensoryFeedback(.warning, trigger: model.stopSent)
        .accessibilityHint("Asks Dourmouse to stop whatever it is doing")
    }
}

struct NoticeBar: View {
    let text: String?

    var body: some View {
        if let text, !text.isEmpty {
            Text(text)
                .font(.footnote)
                .foregroundStyle(.red)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}
