import SwiftUI
import PhotosUI
import DourmouseKit

struct ChatView: View {
    @Environment(AppModel.self) private var model
    @State private var text = ""
    @State private var dictation = Dictation()
    @State private var photoItem: PhotosPickerItem?
    @State private var showPhotos = false
    @State private var showCamera = false

    var body: some View {
        @Bindable var model = model
        NavigationStack {
            VStack(spacing: 0) {
                Picker("Send to", selection: $model.target) {
                    ForEach(DeviceTarget.allCases) { Text($0.rawValue).tag($0) }
                }
                .pickerStyle(.segmented)
                .padding(.horizontal)
                .padding(.vertical, 8)

                ScrollViewReader { proxy in
                    ScrollView {
                        LazyVStack(spacing: 8) {
                            ForEach(model.chatLines) { Bubble(line: $0).id($0.id) }
                            if !model.draft.isEmpty {
                                Bubble(line: ChatLine(id: "draft", mine: false, text: model.draft, caption: nil, at: 0, live: true))
                                    .id("draft")
                            }
                        }
                        .padding(.horizontal)
                    }
                    .onChange(of: model.chatLines.last?.text) { scrollToEnd(proxy) }
                    .onChange(of: model.chatLines.count) { scrollToEnd(proxy) }
                    .onChange(of: model.draft) { scrollToEnd(proxy) }
                }
            }
            .background(Color.groupedBackground)
            .navigationTitle("Dourmouse")
            .inlineTitle()
            .safeAreaInset(edge: .bottom) { bottom }
            .photosPicker(isPresented: $showPhotos, selection: $photoItem, matching: .images)
            .onChange(of: photoItem) { _, item in
                guard let item else { return }
                Task { await sendPhoto(from: item) }
            }
            #if os(iOS)
            .fullScreenCover(isPresented: $showCamera) {
                CameraPicker { data in
                    showCamera = false
                    if let data { Task { await sendPhoto(data: data) } }
                }
                .ignoresSafeArea()
            }
            #endif
        }
    }

    private func scrollToEnd(_ proxy: ScrollViewProxy) {
        withAnimation(.easeOut(duration: 0.15)) {
            proxy.scrollTo(model.draft.isEmpty ? model.chatLines.last?.id : "draft", anchor: .bottom)
        }
    }

    private var bottom: some View {
        VStack(spacing: 8) {
            NoticeBar(text: dictation.problem ?? model.notice)
            HStack(alignment: .bottom, spacing: 8) {
                Button {
                    Task { if let heard = await dictation.toggle() { await model.send(heard, spoken: true) } }
                } label: {
                    Image(systemName: dictation.isRecording ? "stop.circle.fill" : "mic.fill")
                        .frame(width: 40, height: 40)
                        .foregroundStyle(dictation.isRecording ? Color.white : Color.accentColor)
                        .background(dictation.isRecording ? Color.red : Color.cardBackground,
                                    in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
                .accessibilityLabel(dictation.isRecording ? "Stop listening" : "Talk")

                TextField(dictation.isRecording ? dictation.transcript : "Ask Dourmouse", text: $text, axis: .vertical)
                    .lineLimit(1...4)
                    .padding(.horizontal, 10)
                    .frame(minHeight: 40)
                    .background(Color.cardBackground, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                    .submitLabel(.send)
                    .onSubmit(submit)

                Menu {
                    #if os(iOS)
                    Button("Take photo", systemImage: "camera") { showCamera = true }
                    #endif
                    Button("Choose photo", systemImage: "photo") { showPhotos = true }
                } label: {
                    Image(systemName: "camera.fill")
                        .frame(width: 40, height: 40)
                        .background(Color.cardBackground, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
                .accessibilityLabel("Look at a photo")

                Button(action: submit) {
                    Image(systemName: "arrow.up")
                        .fontWeight(.bold)
                        .frame(width: 40, height: 40)
                        .foregroundStyle(.white)
                        .background(Color.accentColor, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
                .disabled(text.trimmingCharacters(in: .whitespaces).isEmpty || model.sending)
                .opacity(text.trimmingCharacters(in: .whitespaces).isEmpty || model.sending ? 0.4 : 1)
                .accessibilityLabel("Send")
            }
            StopButton()
        }
        .padding(.horizontal)
        .padding(.top, 8)
        .padding(.bottom, 4)
        .background(.bar)
    }

    private func submit() {
        let prompt = text
        text = ""
        Task { await model.send(prompt) }
    }

    private func sendPhoto(from item: PhotosPickerItem) async {
        defer { photoItem = nil }
        guard let data = try? await item.loadTransferable(type: Data.self) else { model.notice = "Could not read that photo."; return }
        await sendPhoto(data: data)
    }

    private func sendPhoto(data: Data) async {
        guard let jpeg = ImageScaling.jpeg(from: data) else { model.notice = "Could not read that photo."; return }
        let question = text
        text = ""
        await model.look(jpeg: jpeg, question: question)
    }
}

private struct Bubble: View {
    let line: ChatLine

    var body: some View {
        HStack {
            if line.mine { Spacer(minLength: 48) }
            VStack(alignment: line.mine ? .trailing : .leading, spacing: 2) {
                Text(line.text + (line.live && !line.mine ? " …" : ""))
                    .textSelection(.enabled)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 8)
                    .foregroundStyle(line.mine ? Color.white : Color.primary)
                    .background(line.mine ? Color.accentColor : Color.cardBackground,
                                in: RoundedRectangle(cornerRadius: 16, style: .continuous))
                if let caption = line.caption {
                    Text(caption).font(.caption2).foregroundStyle(.secondary)
                }
            }
            if !line.mine { Spacer(minLength: 48) }
        }
    }
}
