# core/ is the validated model layer: five self-contained, dependency-free
# CLI tools. This __init__ only makes them importable as core.<module> from
# app/ code; it must stay empty of logic so each tool keeps working as a
# standalone script.
