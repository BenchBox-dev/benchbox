ifeq ($(if $(filter file,$(origin LITERAL_VALUE_GOALS)),$(filter-out $(value LITERAL_VALUE_GOALS),$(or $(value MAKECMDGOALS),.default))),)
override .passed_down := $(patsubst COMMAND_LINE_VALUE_%,%,$(filter COMMAND_LINE_VALUE_%,$(.VARIABLES)))
$(foreach .name,$(.passed_down),$(if $(filter command,$(firstword $(origin $(.name)))),$(if $(and $(findstring $(value $(.name)),$(subst $$$$$$$$,$$$$,$(subst $$,$$$$,$(value COMMAND_LINE_VALUE_$(.name))))),$(findstring $(subst $$$$$$$$,$$$$,$(subst $$,$$$$,$(value COMMAND_LINE_VALUE_$(.name)))),$(value $(.name)))),$(eval override $$(.name) := $$(value COMMAND_LINE_VALUE_$$(.name)))$(eval export $$(.name)))))
override .live_values := $(strip $(foreach .name,$(.VARIABLES),$(if $(filter command,$(firstword $(origin $(.name)))),$(if $(findstring $$,$(subst $$$$,,$(value $(.name)))),$(.name)))))
$(foreach .name,$(.live_values),$(eval override $$(.name) := $$(value $$(.name)))$(eval export $$(.name))$(eval export COMMAND_LINE_VALUE_$$(.name) := $$(value $$(.name))))
ifneq ($(.live_values),)
override MAKEOVERRIDES := $(subst $$$$$$$$$$$$$$$$,$$$$$$$$,$(subst $$,$$$$,$(MAKEOVERRIDES)))
endif
endif

define newline


endef
shell_escape = $(subst `,\`,$(subst $$,\$$,$(subst ",\",$(subst \,\\,$(subst $(newline), ,$(1))))))
shell_quote = "$(shell_escape)"
