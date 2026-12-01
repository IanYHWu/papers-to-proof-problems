import Mathlib
import ExprWire

open Lean Elab Command Meta Pipeline

private partial def safeDefinitionSyntax (stx : Syntax) : Bool :=
  match stx with
  | .atom _ value =>
    !(#["by", "run_tac", "run_elab", "elab", "macro", "syntax", "axiom", "sorry", "admit",
         "unsafe", "partial", "initialize", "import", "set_option", "native_decide", "#", "`",
         "where", "termination_by", "decreasing_by", "mutual", "universe", "namespace", "section",
         "end", "attribute", "open", "instance", "structure", "inductive", "class", "private",
         "protected", "scoped", "notation", "opaque"].contains value)
  | .ident _ _ name _ =>
    let value := name.toString
    !(value == "Lean" || value.startsWith "Lean." || value == "IO" || value.startsWith "IO."
      || #["run_tac", "run_elab", "sorry", "sorryAx", "admit", "native_decide"].contains value)
  | .node _ _ args => args.all safeDefinitionSyntax
  | .missing => false

private partial def safeModifiers (stx : Syntax) : Bool :=
  match stx with
  | .atom _ value => value == "noncomputable"
  | .ident .. => false
  | .node _ _ args => args.all safeModifiers
  | .missing => false

private def elabBoundedDefinition (text : String) : CommandElabM Unit := do
  let cmd ← IO.ofExcept <| Parser.runParserCategory (← getEnv) `command text
  unless cmd.getKind == `Lean.Parser.Command.declaration && cmd.getNumArgs == 2
      && (cmd[1].getKind == `Lean.Parser.Command.definition || cmd[1].getKind == `Lean.Parser.Command.abbrev)
      && safeModifiers cmd[0] && safeDefinitionSyntax cmd do
    throwError "bounded definitions require safe ordinary def/abbrev declarations"
  let name := cmd[1][1][0].getId
  let value := name.toString
  if name.isAnonymous || (value.splitOn ".").contains "problemGoal"
      || (value.splitOn ".").contains "pipelineProof" || (← getEnv).contains name then
    throwError "reserved or already defined declaration name"
  elabCommand cmd

private partial def exportClosure (env base : Environment) (name : Name)
    (seen : NameSet := {}) (out : Array Json := #[]) : Except String (NameSet × Array Json) := do
  if base.contains name || seen.contains name then return (seen, out)
  let some ci := env.find? name | throw s!"missing constant {name}"
  let mut seen := seen.insert name
  let mut out := out
  for n in ci.getUsedConstantsAsSet do
    let (s, o) ← exportClosure env base n seen out
    seen := s
    out := o
  return (seen, out.push (← encConstant ci))

elab "#pipeline_export" input:str output:str : command => do
  let payload ← IO.ofExcept <| Json.parse (← IO.FS.readFile input.getString)
  let base ← getEnv
  let definitions ← IO.ofExcept <| payload.getObjValAs? String "definitions"
  let policy := (payload.getObjValAs? String "declaration_policy").toOption
  if policy == some "bounded-definitions-v2" then
    let commands ← IO.ofExcept <| (← IO.ofExcept <| payload.getObjVal? "definition_commands").getArr?
    if commands.size > 32 || definitions.utf8ByteSize > 131072 then throwError "definition budget exceeded"
    let mut bytes := 0
    for item in commands do
      let text ← IO.ofExcept <| item.getStr?
      bytes := bytes + text.utf8ByteSize
      if bytes > 131072 then throwError "definition budget exceeded"
      elabBoundedDefinition text
  else if policy.isSome then
    throwError "unsupported declaration policy"
  else if !definitions.trim.isEmpty then
    let cmd ← IO.ofExcept <| Parser.runParserCategory (← getEnv) `command definitions
    elabCommand cmd
  let statement ← IO.ofExcept <| payload.getObjValAs? String "statement"
  let termStx ← IO.ofExcept <| Parser.runParserCategory (← getEnv) `term statement
  let goal ← runTermElabM fun _ => do
    let e ← Term.elabTermEnsuringType termStx (some (.sort .zero))
    Term.synthesizeSyntheticMVarsNoPostponing
    let e ← instantiateMVars e
    if e.hasMVar then throwError "unresolved statement metavariables"
    return e
  liftCoreM <| addDecl <| .defnDecl {
    name := `problemGoal
    levelParams := []
    type := .sort .zero
    value := goal
    hints := .abbrev
    safety := .safe }
  let proof := (payload.getObjValAs? String "proof").toOption
  if let some proof := proof then
    let termStx ← IO.ofExcept <| Parser.runParserCategory (← getEnv) `term proof
    let term ← runTermElabM fun _ => do
      let e ← Term.elabTermEnsuringType termStx (some (.const `problemGoal []))
      Term.synthesizeSyntheticMVarsNoPostponing
      let e ← instantiateMVars e
      if e.hasMVar then throwError "unresolved proof metavariables"
      return e
    liftCoreM <| addDecl <| .thmDecl {
      name := `pipelineProof
      levelParams := []
      type := .const `problemGoal []
      value := term }
  let name := if proof.isSome then `pipelineProof else `problemGoal
  let (_, declarations) ← IO.ofExcept <| exportClosure (← getEnv) base name
  let pretty ← runTermElabM fun _ => return (← ppExpr goal).pretty
  let constants := goal.getUsedConstants.map Name.toString
  let fields := [("declarations", .arr declarations),
    ("goal", encExpr goal), ("elaborated_goal", toJson pretty), ("constants", toJson constants)]
  let fields := if policy.isSome then fields ++ [("declaration_policy", toJson "bounded-definitions-v2")] else fields
  IO.FS.writeFile output.getString <| (Json.mkObj fields).compress

elab "#pipeline_symbols" input:str output:str : command => do
  let raw ← IO.FS.readFile input.getString
  if raw.utf8ByteSize > 8192 then throwError "symbol query too large"
  let payload ← IO.ofExcept <| Json.parse raw
  let queries ← IO.ofExcept <| (← IO.ofExcept <| payload.getObjVal? "queries").getArr?
  if queries.size > 32 then throwError "too many symbol queries"
  let mut foundRows := #[]
  for item in queries do
    let query ← IO.ofExcept <| item.getStr?
    unless !query.isEmpty && query.length ≤ 128
        && query.toList.all (fun c => c.isAlphanum || c == '_' || c == '.' || c == '\'') do
      throwError "invalid symbol query"
    let mut found := 0
    let env ← getEnv
    if let some ci := env.find? query.toName then
      let type ← runTermElabM fun _ => return (← ppExpr ci.type).pretty
      foundRows := foundRows.push <| Json.mkObj [("query", toJson query), ("name", toJson query),
        ("type", toJson (String.mk (type.toList.take 512)))]
      found := 1
    for (name, ci) in env.constants.toList do
      if found < 4 && name.toString.startsWith (query ++ "_") then
        let type ← runTermElabM fun _ => return (← ppExpr ci.type).pretty
        foundRows := foundRows.push <| Json.mkObj [("query", toJson query), ("name", toJson name.toString),
          ("type", toJson (String.mk (type.toList.take 512)))]
        found := found + 1
  IO.FS.writeFile output.getString <| (Json.mkObj [("schema", toJson "lean-symbol-lookup-v1"),
    ("queries", .arr queries), ("matches", .arr foundRows)]).compress
