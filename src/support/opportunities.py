"""Frozen helpers used by the standalone replay modules."""



def event_action(event, actions):
    """Resolve native observation IDs against a unique executed logical action."""
    from facts import original_key
    contenders = [action for action in actions
                  if action.table and action.id.split(".")[0] == f"s{event.statement}"
                  and ".".join(original_key(action, ("table", *action.table), actions)[1:]) == event.table]
    if event.kind == "E2":
        contenders = [action for action in contenders if action.kind in {"UpdateStmt", "InsertStmt", "DeleteStmt"}]
    elif event.kind == "E3":
        contenders = [action for action in contenders if action.kind in {"IndexStmt", "AT_AddConstraint"}]
    elif event.kind == "E4":
        contenders = [action for action in contenders if action.kind in {"AT_AddConstraint", "AT_ValidateConstraint"}]
    elif event.kind in {"E5", "E6"}:
        column = event.target[0] if event.kind == "E6" and isinstance(event.target, tuple) else event.target
        contenders = [action for action in contenders if action.kind == (
            "AT_SetNotNull" if event.kind == "E5" else "AT_AlterColumnType")
            and any(key[-1] == column for key in action.targets)]
    elif event.kind == "E1":
        contenders = [action for action in contenders if action.kind in
                      {"AT_AddColumn", "AT_AlterColumnType", "TruncateStmt", "DropStmt", "CreateStmt"}]
    return contenders[0] if len(contenders) == 1 else None
