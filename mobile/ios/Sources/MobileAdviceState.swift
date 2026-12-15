import Foundation

struct PolicyCandidateScore {
    let actionId: Int
    let actionType: String
    let tile: String?
    let qValue: Float
    let probability: Float
}

struct PolicyDecision {
    let actionType: String
    let tile: String?
    let reachDahaiTile: String?
    let inferMs: Double
    let topCandidates: [PolicyCandidateScore]
}

/// MobileBridge protects this state with its snapshot lock.
struct MobileAdviceState {
    private(set) var generation: UInt64 = 0
    private(set) var inGame = false
    private(set) var recoveryIncomplete = false
    private(set) var decision: PolicyDecision?
    private(set) var belief: [String: Any]?

    mutating func advance(inGame: Bool, incomplete: Bool, rebuild: Bool) -> UInt64 {
        generation &+= 1
        self.inGame = inGame
        recoveryIncomplete = incomplete
        decision = nil
        if !inGame || incomplete || rebuild { belief = nil }
        return generation
    }

    func allowsInference(_ version: UInt64) -> Bool {
        generation == version && inGame && !recoveryIncomplete
    }

    mutating func publishDecision(_ value: PolicyDecision?, version: UInt64) {
        if allowsInference(version) { decision = value }
    }

    mutating func publishBelief(_ value: [String: Any]?, version: UInt64) {
        if allowsInference(version) { belief = value }
    }

    static func capabilities(policy: Bool, belief: Bool, encoder: Bool) -> [String: Bool] {
        ["automation": false, "auto_join": false, "browser_control": true, "overlay": true,
         "proxinject": false, "belief_radar": belief, "policy_model": policy, "native_encoder": encoder]
    }
}
