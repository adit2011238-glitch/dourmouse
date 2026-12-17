import SwiftUI
import DourmouseKit

struct PairView: View {
    @Environment(AppModel.self) private var model
    @State private var scanning = false

    var body: some View {
        @Bindable var model = model
        NavigationStack {
            Form {
                Section("Mac") {
                    TextField("mac.tailnet.ts.net", text: $model.pairAddress).addressField()
                }
                Section("Code") {
                    TextField("9 digits", text: $model.pairCode).digitsKeyboard()
                }
                Section("This iPhone") {
                    TextField("Name", text: $model.deviceName)
                }
                Section {
                    Button {
                        Task { await model.pair() }
                    } label: {
                        HStack {
                            Text("Pair")
                            if model.pairing { Spacer(); ProgressView() }
                        }
                    }
                    .disabled(model.pairing || model.pairAddress.isEmpty || model.pairCode.isEmpty)
                    #if os(iOS)
                    Button("Scan QR") { scanning = true }
                    #endif
                } footer: {
                    if let error = model.pairError { Text(error).foregroundStyle(.red) }
                }
            }
            .navigationTitle("Pair")
            #if os(iOS)
            .sheet(isPresented: $scanning) {
                QRSheet { text in
                    scanning = false
                    model.apply(PairingInput.parse(text))
                }
            }
            #endif
        }
    }
}
