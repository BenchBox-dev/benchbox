override .live_values := $(strip $(foreach .name,$(.VARIABLES),$(if $(filter command,$(firstword $(origin $(.name)))),$(if $(findstring $$,$(subst $$$$,,$(value $(.name)))),$(.name)))))
$(foreach .name,$(.live_values),$(eval override $$(.name) := $$(value $$(.name)))$(eval export $$(.name)))
ifneq ($(.live_values),)
override MAKEOVERRIDES := $(subst $$$$$$$$$$$$$$$$,$$$$$$$$,$(subst $$,$$$$,$(MAKEOVERRIDES)))
endif

define newline


endef
shell_escape = $(subst `,\`,$(subst $$,\$$,$(subst ",\",$(subst \,\\,$(subst $(newline), ,$(1))))))
shell_quote = "$(shell_escape)"
