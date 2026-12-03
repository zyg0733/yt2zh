import SwiftUI
import AppKit

struct BuiltInRoleEditor: View {
    @EnvironmentObject private var store: JobStore
    let role: InferenceRole
    @Binding var configuration: ProviderServiceConfig
    @State private var savedExternal: ProviderRoleBinding?
    @State private var showDetails = false

    private var binding: ProviderRoleBinding? { configuration.roles[role] }
    private var managed: Bool { configuration.profile(for: role)?.dialect.isBuiltIn == true }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if role == .rewrite {
                Toggle("配音过长时尝试改写", isOn: Binding(get: { binding != nil }, set: { enabled in
                    configuration.roles.rewrite = enabled ? BuiltInModels.binding(for: .rewrite) : nil
                }))
            }
            if binding != nil {
                Picker("运行方式", selection: Binding(get: { managed }, set: { local in selectExecution(local) })) {
                    Text("App 内置 MLX").tag(true)
                    Text("外部服务").tag(false)
                }
                .accessibilityLabel("\(role.displayName)执行方式")
                .accessibilityIdentifier("newJob.role.\(role.rawValue).execution")
                if managed {
                    LocalModelRow(role: role, showsRole: false)
                    DisclosureGroup("\(role.displayName)参数", isExpanded: $showDetails) {
                        VStack(alignment: .leading, spacing: 7) {
                            if role == .asr {
                                TextField("原语言（留空自动识别）", text: string(\.language))
                                TextField("术语提示", text: string(\.prompt))
                                if binding?.timestampMode == .word {
                                    Button("清除识别的独立词时间要求") { configuration.roles.asr.timestampMode = nil }
                                }
                            } else if role == .tts {
                                TextField("配音语言", text: string(\.language))
                                if binding?.voice != nil {
                                    Button("清除预置音色") { configuration.roles.tts.voice = nil }
                                }
                                Text("使用参考音频克隆音色，请在来源与输出页开启保留演讲者音色。")
                                    .font(.caption).foregroundStyle(.secondary)
                            } else {
                                TextField("生成温度（0–2）", text: Binding(get: {
                                    binding?.temperature.map { String($0) } ?? ""
                                }, set: { configuration.roles[role]?.temperature = Double($0) }))
                                TextField("最大输出 Token", value: Binding(get: { binding?.maxTokens ?? 4096 },
                                    set: { configuration.roles[role]?.maxTokens = $0 }), format: .number.grouping(.never))
                            }
                        }.padding(.top, 5)
                    }.font(.caption)
                } else {
                    ProviderRoleEditor(role: role, configuration: $configuration)
                }
            }
        }
    }
    private func string(_ field: WritableKeyPath<ProviderRoleBinding, String?>) -> Binding<String> {
        Binding(get: { binding?[keyPath: field] ?? "" }, set: { value in
            configuration.roles[role]?[keyPath: field] = value.isEmpty ? nil : value
        })
    }
    private func selectExecution(_ local: Bool) {
        if local {
            savedExternal = binding
            var native = BuiltInModels.binding(for: role)
            if role == .asr {
                native.language = binding?.language; native.prompt = binding?.prompt
                native.timestampMode = binding?.timestampMode
            } else if role == .tts { native.voice = binding?.voice }
            configuration.roles[role] = native
        } else if let savedExternal, configuration.providers.contains(where: { $0.id == savedExternal.providerID }) {
            configuration.roles[role] = savedExternal
        } else if var profile = ProviderServiceConfig.localDual.profile(for: role),
                  let external = ProviderServiceConfig.localDual.roles[role] {
            if !configuration.providers.contains(where: { $0.id == profile.id }) {
                if !DevelopmentTestSession.isRequested {
                    profile.baseURL = profile.dialect == .omlx ? OmlxSettings.effectiveBaseURL : LmstudioSettings.effectiveBaseURL
                    if let host = URLComponents(string: profile.baseURL)?.host, !ProviderEndpointPolicy.isLoopback(host) {
                        profile.deployment = .remote
                        profile.discovery = .disabled
                    }
                }
                configuration.providers.append(profile)
            }
            configuration.roles[role] = external
        }
    }
}

struct ModelDownloadHelp: View {
    /// These three repository names are chosen by the App, never supplied by a service.
    let name: String

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            if let address = URL(string: "https://huggingface.co/mlx-community/" + name) {
                Link(destination: address) {
                    Label("在 Hugging Face 查看模型", systemImage: "arrow.up.right.square")
                }.disabled(DevelopmentTestSession.isRequested)
            }
            Text(name).font(.caption.monospaced()).textSelection(.enabled)
            Text("手动下载完整模型后，选择本地目录并重新检查。使用 Hugging Face CLI 时可用 --local-dir 保存独立文件。")
                .font(.caption).foregroundStyle(.secondary)
        }
    }
}
