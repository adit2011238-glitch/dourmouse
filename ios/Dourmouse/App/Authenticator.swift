import Foundation
import LocalAuthentication

enum AuthFailure: Error, Equatable {
    case cancelled
    case unavailable      // no passcode set, so there is nothing to unlock with
    case failed(String)

    var message: String {
        switch self {
        case .cancelled: return "Locked."
        case .unavailable: return "Set a passcode on this iPhone to use Dourmouse."
        case .failed(let text): return text
        }
    }
}

protocol Authenticating: Sendable {
    func authenticate(reason: String) async -> Result<Void, AuthFailure>
}

/// Face ID, falling back to the iPhone passcode. Fails closed: with no passcode set the app stays locked.
struct BiometricAuthenticator: Authenticating {
    func authenticate(reason: String) async -> Result<Void, AuthFailure> {
        let context = LAContext()
        var error: NSError?
        guard context.canEvaluatePolicy(.deviceOwnerAuthentication, error: &error) else { return .failure(.unavailable) }
        do {
            _ = try await context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason)
            return .success(())
        } catch let error as LAError where error.code == .userCancel || error.code == .appCancel || error.code == .systemCancel {
            return .failure(.cancelled)
        } catch {
            return .failure(.failed(error.localizedDescription))
        }
    }
}
