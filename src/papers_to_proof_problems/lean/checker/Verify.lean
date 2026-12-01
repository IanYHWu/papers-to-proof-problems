import Mathlib
import ExprWire
import Lean.Replay
import Lean.Util.CollectAxioms

open Lean Elab Command Pipeline

private def loadPacket (path : String) : IO Json := do
  let data ← IO.FS.readFile path
  if data.utf8ByteSize > 16777216 then throw <| IO.userError "packet too large"
  IO.ofExcept <| Json.parse data

private def replayPacket (env : Environment) (packet : Json) (proof : Bool) : IO Environment := do
  let declarations ← IO.ofExcept <| (← IO.ofExcept <| packet.getObjVal? "declarations").getArr?
  if declarations.size > 2048 then throw <| IO.userError "too many declarations"
  let mut constants : Std.HashMap Name ConstantInfo := {}
  for j in declarations do
    let ci ← IO.ofExcept <| decConstant j
    if env.contains ci.name then
      let some old := env.find? ci.name | throw <| IO.userError "missing declaration"
      let oldWire ← IO.ofExcept <| encConstant old
      -- Compare canonical decoded declarations, so equivalent legacy tree and
      -- compact DAG packets obey exactly the same fixed-declaration boundary.
      let submittedWire ← IO.ofExcept <| encConstant ci
      if oldWire != submittedWire then throw <| IO.userError "attempt to change a fixed declaration"
    else
      if constants.contains ci.name then throw <| IO.userError "duplicate declaration"
      let ci ← if ci.name == `pipelineProof then
        match ci with
        | .thmInfo d => pure <| .thmInfo { d with type := .const `problemGoal [], levelParams := [] }
        | _ => throw <| IO.userError "pipelineProof must be a theorem of the fixed target"
        else pure ci
      constants := constants.insert ci.name ci
  if proof && !constants.contains `pipelineProof then throw <| IO.userError "missing proof"
  let result ← env.replay constants
  if proof then
    let some (.thmInfo checkedTheorem) := result.find? `pipelineProof
      | throw <| IO.userError "missing checked theorem"
    unless checkedTheorem.type == .const `problemGoal [] && checkedTheorem.levelParams.isEmpty do
      throw <| IO.userError "proof theorem has an incorrect fixed target"
  return result

elab "#pipeline_verify" goalPath:str proofPath:str output:str : command => do
  let goalPacket ← loadPacket goalPath.getString
  let mut env ← replayPacket (← getEnv) goalPacket false
  let some goal := env.find? `problemGoal | throwError "missing goal"
  unless goal.type == .sort .zero do throwError "goal is not Prop"
  let proof := !proofPath.getString.isEmpty
  if proof then
    let packet ← loadPacket proofPath.getString
    let g ← IO.ofExcept <| packet.getObjVal? "goal"
    let expected ← IO.ofExcept <| goalPacket.getObjVal? "goal"
    unless g == expected do throwError "goal changed during proof elaboration"
    env ← replayPacket env packet true
  setEnv env
  let name := if proof then `pipelineProof else `problemGoal
  let axioms ← collectAxioms name
  let allowed := #[`propext, `Classical.choice, `Quot.sound]
  unless axioms.all allowed.contains do throwError "nonstandard axioms: {axioms}"
  IO.FS.writeFile output.getString <| (Json.mkObj [("verified", toJson true),
    ("axioms", toJson (axioms.map Name.toString)), ("kernel_replayed", toJson true)]).compress
