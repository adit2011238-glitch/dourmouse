import SwiftUI
import DourmouseKit

struct ApprovalsView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        NavigationStack {
            Group {
                if model.conversation.pending.isEmpty {
                    ContentUnavailableView("Nothing waiting", systemImage: "checkmark.circle")
                } else {
                    List(model.conversation.pending) { ApprovalRow(approval: $0) }
                        .groupedList()
                }
            }
            .navigationTitle("Approvals")
            .safeAreaInset(edge: .bottom) {
                VStack(spacing: 8) {
                    NoticeBar(text: model.notice)
                    StopButton()
                }
                .padding(.horizontal).padding(.top, 8).padding(.bottom, 4)
                .background(.bar)
            }
        }
    }
}

private struct ApprovalRow: View {
    @Environment(AppModel.self) private var model
    let approval: Approval
    @State private var details: String?
    @State private var loading = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(approval.prompt).font(.body.weight(.semibold))
            if let risk = approval.risk, !risk.isEmpty {
                Text("\(risk.capitalized) risk").font(.footnote).foregroundStyle(risk.lowercased() == "high" ? .red : .secondary)
            }
            if let details {
                Text(details).font(.system(.footnote, design: .monospaced)).foregroundStyle(.secondary).textSelection(.enabled)
            } else if approval.detailsId != nil {
                Button(loading ? "Loading" : "Show all") {
                    loading = true
                    Task { details = await model.details(for: approval) ?? "That detail is no longer available."; loading = false }
                }
                .font(.footnote)
                .buttonStyle(.borderless)
            }
            HStack(spacing: 10) {
                Button(role: .destructive) { Task { await model.answer(approval, approved: false) } } label: {
                    Text("Deny").frame(maxWidth: .infinity, minHeight: 32)
                }
                .buttonStyle(.bordered)
                Button { Task { await model.answer(approval, approved: true) } } label: {
                    Text("Approve").frame(maxWidth: .infinity, minHeight: 32)
                }
                .buttonStyle(.borderedProminent)
                .tint(.green)
            }
            .buttonBorderShape(.roundedRectangle(radius: 10))
        }
        .padding(.vertical, 4)
    }
}
