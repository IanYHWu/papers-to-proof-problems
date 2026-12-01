import Lean

/- A data-only wire format. The verifier never imports contestant oleans or executes tactics. -/
namespace Pipeline
open Lean

def arr (xs : List Json) : Json := .arr xs.toArray
def str (s : String) : Json := toJson s

private def expectArity (a : Array Json) (n : Nat) : Except String Unit := do
  unless a.size == n do throw "invalid wire node arity"

def encName : Name → Json
  | .anonymous => arr [str "a"]
  | .str p s => arr [str "s", encName p, str s]
  | .num p n => arr [str "n", encName p, toJson n]

partial def decName (j : Json) : Except String Name := do
  let a ← j.getArr?
  match ← (← j.getArrVal? 0).getStr? with
  | "a" => do
    expectArity a 1
    return .anonymous
  | "s" => do
    expectArity a 3
    return .str (← decName a[1]!) (← a[2]!.getStr?)
  | "n" => do
    expectArity a 3
    return .num (← decName a[1]!) (← a[2]!.getNat?)
  | _ => throw "invalid name"

def encLevel : Level → Json
  | .zero => arr [str "z"]
  | .succ u => arr [str "s", encLevel u]
  | .max u v => arr [str "m", encLevel u, encLevel v]
  | .imax u v => arr [str "i", encLevel u, encLevel v]
  | .param n => arr [str "p", encName n]
  | .mvar _ => arr [str "invalid"]

partial def decLevel (j : Json) : Except String Level := do
  let a ← j.getArr?
  match ← (← j.getArrVal? 0).getStr? with
  | "z" => do
    expectArity a 1
    return .zero
  | "s" => do
    expectArity a 2
    return .succ (← decLevel a[1]!)
  | "m" => do
    expectArity a 3
    return .max (← decLevel a[1]!) (← decLevel a[2]!)
  | "i" => do
    expectArity a 3
    return .imax (← decLevel a[1]!) (← decLevel a[2]!)
  | "p" => do
    expectArity a 2
    return .param (← decName a[1]!)
  | _ => throw "invalid universe"

def encBinder : BinderInfo → Nat
  | .default => 0 | .implicit => 1 | .strictImplicit => 2 | .instImplicit => 3

def decBinder (n : Nat) : Except String BinderInfo :=
  match n with
  | 0 => .ok .default | 1 => .ok .implicit | 2 => .ok .strictImplicit
  | 3 => .ok .instImplicit | _ => .error "invalid binder"

partial def encExpr : Expr → Json
  | .bvar n => arr [str "b", toJson n]
  | .sort l => arr [str "s", encLevel l]
  | .const n ls => arr [str "c", encName n, toJson (ls.map encLevel)]
  | .app f x => arr [str "a", encExpr f, encExpr x]
  | .lam n t b bi => arr [str "l", encName n, encExpr t, encExpr b, toJson (encBinder bi)]
  | .forallE n t b bi => arr [str "f", encName n, encExpr t, encExpr b, toJson (encBinder bi)]
  | .letE n t v b nd => arr [str "e", encName n, encExpr t, encExpr v, encExpr b, toJson nd]
  | .lit (.natVal n) => arr [str "n", toJson n]
  | .lit (.strVal s) => arr [str "t", str s]
  | .mdata _ e => encExpr e
  | .proj n i e => arr [str "p", encName n, toJson i, encExpr e]
  | _ => arr [str "invalid"]

/- Constant bodies are expression DAGs in Lean. Expanding a shared proof into a
   JSON tree can exceed the packet limit even for a small, ordinary proof. Keep
   the old tree encoder for the top-level goal and semantic-lint consumers. -/
def maxExprDagNodes : Nat := 500000

private structure ExprDagState where
  nodes : Array Json := #[]
  seen : ExprStructMap Nat := {}
  canonical : Std.HashMap Json Nat := {}

private abbrev ExprDagM := StateT ExprDagState (Except String)

private partial def encExprDagNode (e : Expr) : ExprDagM Nat := do
  if let .mdata _ body := e then return ← encExprDagNode body
  if let some index := (← get).seen.get? { val := e } then return index
  let node ← match e with
    | .bvar n => pure <| arr [str "b", toJson n]
    | .sort level => pure <| arr [str "s", encLevel level]
    | .const name levels => pure <| arr [str "c", encName name, toJson (levels.map encLevel)]
    | .app fn arg => do
      let fn ← encExprDagNode fn
      let arg ← encExprDagNode arg
      pure <| arr [str "a", toJson fn, toJson arg]
    | .lam name type body binder => do
      let type ← encExprDagNode type
      let body ← encExprDagNode body
      pure <| arr [str "l", encName name, toJson type, toJson body, toJson (encBinder binder)]
    | .forallE name type body binder => do
      let type ← encExprDagNode type
      let body ← encExprDagNode body
      pure <| arr [str "f", encName name, toJson type, toJson body, toJson (encBinder binder)]
    | .letE name type value body nondep => do
      let type ← encExprDagNode type
      let value ← encExprDagNode value
      let body ← encExprDagNode body
      pure <| arr [str "e", encName name, toJson type, toJson value, toJson body, toJson nondep]
    | .lit (.natVal n) => pure <| arr [str "n", toJson n]
    | .lit (.strVal s) => pure <| arr [str "t", str s]
    | .proj name index body => do
      let body ← encExprDagNode body
      pure <| arr [str "p", encName name, toJson index, toJson body]
    | _ => throw "open or invalid expression"
  let state ← get
  -- This second cache canonicalizes erased metadata as well as shared nodes.
  -- It makes decoding and re-encoding deterministic across both wire formats.
  if let some index := state.canonical.get? node then
    set { state with seen := state.seen.insert { val := e } index }
    return index
  if state.nodes.size >= maxExprDagNodes then throw "too many expression DAG nodes"
  let index := state.nodes.size
  set { state with nodes := state.nodes.push node, seen := state.seen.insert { val := e } index, canonical := state.canonical.insert node index }
  return index

def encExprDag (e : Expr) : Except String Json := do
  let (root, state) ← (encExprDagNode e).run {}
  return Json.mkObj [("format", str "lean-expr-dag-v1"), ("root", toJson root), ("nodes", .arr state.nodes)]

private def dagRef (previous : Array Expr) (j : Json) : Except String Expr := do
  let index ← j.getNat?
  -- Only already decoded nodes exist here: forward, cyclic and out-of-range
  -- references all fail without recursion or reference-driven allocation.
  let some value := previous[index]? | throw "invalid expression DAG backward reference"
  return value

private def decExprDagNode (previous : Array Expr) (j : Json) : Except String Expr := do
  let a ← j.getArr?
  match ← (← j.getArrVal? 0).getStr? with
  | "b" => do
    expectArity a 2
    return .bvar (← a[1]!.getNat?)
  | "s" => do
    expectArity a 2
    return .sort (← decLevel a[1]!)
  | "c" => do
    expectArity a 3
    return .const (← decName a[1]!) (← (← a[2]!.getArr?).toList.mapM decLevel)
  | "a" => do
    expectArity a 3
    return .app (← dagRef previous a[1]!) (← dagRef previous a[2]!)
  | "l" => do
    expectArity a 5
    return .lam (← decName a[1]!) (← dagRef previous a[2]!) (← dagRef previous a[3]!) (← decBinder (← a[4]!.getNat?))
  | "f" => do
    expectArity a 5
    return .forallE (← decName a[1]!) (← dagRef previous a[2]!) (← dagRef previous a[3]!) (← decBinder (← a[4]!.getNat?))
  | "e" => do
    expectArity a 6
    return .letE (← decName a[1]!) (← dagRef previous a[2]!) (← dagRef previous a[3]!) (← dagRef previous a[4]!) (← fromJson? a[5]!)
  | "n" => do
    expectArity a 2
    return .lit (.natVal (← a[1]!.getNat?))
  | "t" => do
    expectArity a 2
    return .lit (.strVal (← a[1]!.getStr?))
  | "p" => do
    expectArity a 4
    return .proj (← decName a[1]!) (← a[2]!.getNat?) (← dagRef previous a[3]!)
  | _ => throw "open or invalid expression DAG node"

def decExprDag (j : Json) : Except String Expr := do
  unless (← j.getObjValAs? String "format") == "lean-expr-dag-v1" do
    throw "unsupported expression DAG format"
  let nodes ← (← j.getObjVal? "nodes").getArr?
  if nodes.isEmpty || nodes.size > maxExprDagNodes then throw "invalid expression DAG node count"
  let root ← (← j.getObjVal? "root").getNat?
  if root >= nodes.size then throw "invalid expression DAG root"
  let mut previous : Array Expr := #[]
  for node in nodes do
    let value ← decExprDagNode previous node
    previous := previous.push value
  return ← dagRef previous (toJson root)

private partial def decExprTree (j : Json) : Except String Expr := do
  let a ← j.getArr?
  match ← (← j.getArrVal? 0).getStr? with
  | "b" => do
    expectArity a 2
    return .bvar (← a[1]!.getNat?)
  | "s" => do
    expectArity a 2
    return .sort (← decLevel a[1]!)
  | "c" => do
    expectArity a 3
    return .const (← decName a[1]!) (← (← a[2]!.getArr?).toList.mapM decLevel)
  | "a" => do
    expectArity a 3
    return .app (← decExprTree a[1]!) (← decExprTree a[2]!)
  | "l" => do
    expectArity a 5
    return .lam (← decName a[1]!) (← decExprTree a[2]!) (← decExprTree a[3]!) (← decBinder (← a[4]!.getNat?))
  | "f" => do
    expectArity a 5
    return .forallE (← decName a[1]!) (← decExprTree a[2]!) (← decExprTree a[3]!) (← decBinder (← a[4]!.getNat?))
  | "e" => do
    expectArity a 6
    return .letE (← decName a[1]!) (← decExprTree a[2]!) (← decExprTree a[3]!) (← decExprTree a[4]!) (← fromJson? a[5]!)
  | "n" => do
    expectArity a 2
    return .lit (.natVal (← a[1]!.getNat?))
  | "t" => do
    expectArity a 2
    return .lit (.strVal (← a[1]!.getStr?))
  | "p" => do
    expectArity a 4
    return .proj (← decName a[1]!) (← a[2]!.getNat?) (← decExprTree a[3]!)
  | _ => throw "open or invalid expression"

def decExpr (j : Json) : Except String Expr :=
  match j with
  | .arr _ => decExprTree j
  | .obj _ => decExprDag j
  | _ => throw "expression must be a legacy tree or a typed DAG"

def encConstant (ci : ConstantInfo) : Except String Json := do
  let kind ← match ci with
    | .defnInfo d => if d.safety == .safe then pure "def" else throw "unsafe definition"
    | .thmInfo _ => pure "thm"
    | .opaqueInfo d => if !d.isUnsafe then pure "opaque" else throw "unsafe opaque"
    | _ => throw s!"unsupported new declaration {ci.name}"
  let some value := ci.value? | throw "declaration has no value"
  return Json.mkObj [("kind", str kind), ("name", encName ci.name),
    ("levels", toJson (ci.levelParams.map encName)), ("type", ← encExprDag ci.type), ("value", ← encExprDag value)]

def decConstant (j : Json) : Except String ConstantInfo := do
  let name ← decName (← j.getObjVal? "name")
  let levelParams ← ((← (← j.getObjVal? "levels").getArr?).toList.mapM decName)
  let type ← decExpr (← j.getObjVal? "type")
  let value ← decExpr (← j.getObjVal? "value")
  match ← j.getObjValAs? String "kind" with
  | "def" => return .defnInfo { name, levelParams, type, value, hints := .opaque, safety := .safe }
  | "thm" => return .thmInfo { name, levelParams, type, value }
  | "opaque" => return .opaqueInfo { name, levelParams, type, value, isUnsafe := false }
  | _ => throw "only checked definitions and theorems may be replayed"
end Pipeline
