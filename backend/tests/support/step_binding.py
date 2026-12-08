"""The ``StepToolBinding`` a test hands ``agent.processor.process_step``.

The loop binds every step from its catalogue (``ToolRuntime.bind_provider``);
a test that drives one step directly states the same binding here.
"""


def step_binding(tools, model_id: str = "test/model", *, lookup=None, executable=None, names=None,
                 digest: str | None = None, dialect: str | None = None):
    """The binding of a step that offers ``tools``.

    Unless overridden, each tool is executable and called under its own name
    (``lookup``, ``executable``, ``names``), and the wire identity is the one
    ``model_id`` gives those names (``digest`` and ``dialect``, stated together).
    """
    from agent.model.llm import provider_tool_binding
    from agent.tools.runtime import StepToolBinding

    lookup = dict(tools if lookup is None else lookup)
    names = dict(names) if names is not None else {key: key for key in tools}
    if (digest is None) != (dialect is None):
        raise ValueError("state the provider binding digest and dialect together")
    if digest is None:
        provider = provider_tool_binding(model_id, provider_to_canonical=names)
        digest, dialect = provider.digest(), provider.dialect
    return StepToolBinding(lookup, frozenset(lookup if executable is None else executable), names, digest, dialect)


def runtime_binding(runtime, model_id: str = "test/model"):
    """The binding the loop gives a step whose catalogue planned ``runtime`` (a ``ToolRuntime``)."""
    from agent.model.llm import provider_tool_binding

    provider = provider_tool_binding(model_id, provider_to_canonical=dict(runtime.provider_to_canonical))
    return runtime.bind_provider(provider.digest(), provider.dialect)
