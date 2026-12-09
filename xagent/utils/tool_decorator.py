# Standard library imports
import asyncio
import functools
import inspect
import types
import enum
from typing import Any, Callable, Dict, Literal, Optional, Union, get_args, get_origin, get_type_hints


def _create_async_wrapper(func: Callable) -> Callable:
    """Return an async callable while preserving function metadata."""
    if asyncio.iscoroutinefunction(func):
        if not inspect.ismethod(func):
            return func
        # A bound method cannot hold instance-specific tool metadata.
        @functools.wraps(func)
        async def bound_tool(*args, **kwargs):
            return await func(*args, **kwargs)

        return bound_tool

    @functools.wraps(func)
    async def async_wrapper(*args, **kwargs):
        return await asyncio.to_thread(func, *args, **kwargs)

    return async_wrapper


def python_type_to_openai_type(py_type: Any) -> Dict[str, Any]:
    """Convert Python types to OpenAI function call parameter schema."""
    # Enums -> enum schema based on member values
    if inspect.isclass(py_type) and issubclass(py_type, enum.Enum):
        values = [m.value for m in py_type]
        if values:
            base_type = "boolean" if isinstance(values[0], bool) else "integer" if isinstance(values[0], int) else "number" if isinstance(values[0], float) else "string"
            return {"type": base_type, "enum": values}
        return {"type": "string", "enum": []}

    # Basic type mappings
    basic_types = {
        int: {"type": "integer"}, float: {"type": "number"}, bool: {"type": "boolean"}, 
        str: {"type": "string"}, list: {"type": "array", "items": {"type": "string"}}, 
        dict: {"type": "object"}
    }
    if py_type in basic_types:
        return basic_types[py_type]

    origin = get_origin(py_type)
    args = get_args(py_type)

    # Literal
    if origin is Literal and args:
        base_type = "boolean" if isinstance(args[0], bool) else "integer" if isinstance(args[0], int) else "number" if isinstance(args[0], float) else "string"
        return {"type": base_type, "enum": list(args)}

    # Union and Optional
    if origin is Union:
        non_none_args = [a for a in args if a is not type(None)]
        if non_none_args:
            return python_type_to_openai_type(non_none_args[0])

    if isinstance(py_type, types.UnionType):
        union_args = getattr(py_type, "__args__", ())
        if union_args:
            non_none_args = [a for a in union_args if a is not type(None)]
            if non_none_args:
                return python_type_to_openai_type(non_none_args[0])

    # Sequence-like -> array
    if origin in (list, set, tuple):
        item_schema = python_type_to_openai_type(args[0]) if args else {"type": "string"}
        return {"type": "array", "items": item_schema}

    # Mapping/Dict -> object
    if origin in (dict,):
        if len(args) == 2:
            # Check if key type is string-like
            key_type = args[0]
            if key_type in (Any, str) or (get_origin(key_type) is Literal and all(isinstance(a, str) for a in get_args(key_type))):
                return {"type": "object", "additionalProperties": python_type_to_openai_type(args[1])}
        return {"type": "object"}

    return {"type": "string"}


def function_tool(
    name: Optional[str] = None,
    description: Optional[str] = None,
    strict: bool = False,
    param_descriptions: Optional[Dict[str, str]] = None,
    retry_safety: Literal["read_only", "idempotent", "external"] = "external",
    exposed_parameters: Optional[set[str]] = None,
) -> Callable[[Callable], Callable]:
    """Decorator to convert Python functions into OpenAI function call tools."""
    
    if retry_safety not in {"read_only", "idempotent", "external"}:
        raise ValueError("Invalid tool retry safety")

    def decorator(func: Callable) -> Callable:
        # Generate tool spec
        signature = inspect.signature(func)
        type_hints = get_type_hints(func)
        
        # Build parameters
        properties = {}
        required = []
        
        for param in signature.parameters.values():
            if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                continue
            
            if exposed_parameters is not None and param.name not in exposed_parameters:
                continue
            param_type = type_hints.get(param.name, str)
            param_schema = python_type_to_openai_type(param_type)
            
            if param_descriptions and param.name in param_descriptions:
                param_schema["description"] = param_descriptions[param.name]
            
            properties[param.name] = param_schema
            
            if param.default is param.empty:
                required.append(param.name)
        
        # Build tool spec
        function_spec = {
            "name": name or func.__name__,
            "description": description or (func.__doc__.split('\n')[0] if func.__doc__ else f"Function {func.__name__}"),
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            }
        }
        if strict:
            function_spec["strict"] = True

        tool_spec = {
            "type": "function",
            "function": function_spec,
        }

        # Create async wrapper using first principles approach
        async_func = _create_async_wrapper(func)

        # Attach metadata
        async_func.tool_spec = tool_spec
        async_func.retry_safety = retry_safety
        if name and inspect.ismethod(func):
            async_func.__name__ = name
        return async_func

    return decorator
