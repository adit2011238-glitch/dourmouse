import SwiftUI
import DourmouseKit

struct PhoneView: View {
    @Environment(AppModel.self) private var model
    @State private var confirming = false

    var body: some View {
        @Bindable var model = model
        NavigationStack {
            List {
                Section("This iPhone") {
                    LabeledContent("Name", value: model.credentials?.name ?? "")
                    LabeledContent("Mac", value: model.credentials?.address.display ?? "")
                }
                Section {
                    Picker("Device", selection: $model.target) {
                        ForEach(DeviceTarget.allCases) { Text($0.rawValue).tag($0) }
                    }
                    .pickerStyle(.segmented)
                } header: {
                    Text("Send to")
                } footer: {
                    Text("A hint added to what you ask. Dourmouse decides where the work runs.")
                }
                Section {
                    Button("Lock now") { model.lock() }
                }
                Section {
                    Button("Revoke this phone", role: .destructive) { confirming = true }
                } footer: {
                    Text("Trading is watch only here. This app cannot place orders.")
                }
            }
            .groupedList()
            .navigationTitle("iPhone")
            .confirmationDialog("Revoke this phone?", isPresented: $confirming, titleVisibility: .visible) {
                Button("Revoke", role: .destructive) { Task { await model.revoke() } }
            } message: {
                Text("The Mac forgets this iPhone and its token is deleted. You pair again with a new code.")
            }
        }
    }
}
